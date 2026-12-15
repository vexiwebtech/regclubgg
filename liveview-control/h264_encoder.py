"""Software H.264 (x264) encoder for the live-view feed — OPT-IN, additive, control-safe.

Wraps PyAV/libx264. Produces Annex-B access units (SPS/PPS inline before each IDR keyframe) suitable for
browser WebCodecs VideoDecoder on the dashboard. JPEG remains the default/fallback and the ONLY path for
control connections (H.264/MSE adds buffering latency that would hurt click accuracy), so this never touches
the control path.

Measured on the reg box (AMD EPYC, 8 core, poker-like content): crop 418x780 ~0.28 core @60fps; 720p ~1.0
core; static screens ~0.5 Mbps (temporal compression => near-zero bytes when nothing moves, so we can run a
flat 60fps without the JPEG 'floor' hack). No hardware encoder on these VMs, so this is software x264.
"""
import av
import numpy as np


def _iter_nals(buf):
    """Yield (nal_type, start_idx_of_nal_header) for each Annex-B NAL in buf."""
    i, n = 0, len(buf)
    while i < n - 3:
        if buf[i] == 0 and buf[i + 1] == 0 and (buf[i + 2] == 1 or (buf[i + 2] == 0 and i + 3 < n and buf[i + 3] == 1)):
            j = i + (3 if buf[i + 2] == 1 else 4)
            if j < n:
                yield (buf[j] & 0x1F, j)
            i = j
        else:
            i += 1


def codec_string_from_au(au):
    """Derive the WebCodecs 'avc1.PPCCLL' string from the SPS NAL in an Annex-B access unit, or None."""
    for nal_type, hdr in _iter_nals(au):
        if nal_type == 7 and hdr + 3 < len(au):   # SPS: [hdr][profile_idc][constraints][level_idc]
            return "avc1.%02X%02X%02X" % (au[hdr + 1], au[hdr + 2], au[hdr + 3])
    return None


class H264Encoder:
    def __init__(self, width, height, fps=60, crf=23, gop_seconds=2):
        # libx264 + yuv420p requires EVEN dimensions. An odd capture size (e.g. the 545x1007 ClubGG launch
        # banner) makes avcodec_open2 fail with a generic ExternalError that LOOKS like x264 "resource
        # exhaustion" but isn't -- it fires deterministically on the odd frame. Round DOWN to even here;
        # encode() already resizes any mismatched input to self.width/self.height, so this is the only line.
        self.width = max(2, int(width) & ~1)
        self.height = max(2, int(height) & ~1)
        self.fps = int(fps)
        self._cc = av.CodecContext.create("libx264", "w")
        self._cc.width = self.width
        self._cc.height = self.height
        self._cc.pix_fmt = "yuv420p"
        self._cc.framerate = self.fps
        # veryfast + zerolatency = no B-frames, no lookahead -> low latency, cheap CPU.
        # g = keyframe interval; repeat SPS/PPS before every IDR so a mid-stream viewer can start on any keyframe.
        self._cc.options = {
            "preset": "veryfast",
            "tune": "zerolatency",
            "crf": str(crf),
            "g": str(max(1, int(fps * gop_seconds))),
            "x264-params": "repeat-headers=1:scenecut=0",
        }
        self._pts = 0
        self._force_key = True   # first frame must be a keyframe
        self.codec_string = None  # 'avc1.PPCCLL' parsed from the real SPS (matches isConfigSupported on the viewer)

    def request_keyframe(self):
        """Force the next encoded frame to be an IDR keyframe (for a newly joined viewer or a mode switch)."""
        self._force_key = True

    def encode(self, rgb_arr):
        """Encode one RGB frame (HxWx3 uint8). Returns a list of (bytes, is_keyframe) Annex-B access units."""
        if rgb_arr.shape[1] != self.width or rgb_arr.shape[0] != self.height:
            # resolution changed under us (e.g. crop size drift) -> caller should rebuild; be safe meanwhile
            from PIL import Image
            rgb_arr = np.asarray(Image.fromarray(rgb_arr).resize((self.width, self.height)))
        vf = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgb_arr), format="rgb24").reformat(format="yuv420p")
        vf.pts = self._pts
        if self._force_key:
            vf.pict_type = av.video.frame.PictureType.I
            self._force_key = False
        self._pts += 1
        out = []
        for pkt in self._cc.encode(vf):
            data = bytes(pkt); is_key = bool(pkt.is_keyframe)
            if is_key and self.codec_string is None:
                cs = codec_string_from_au(data)
                if cs: self.codec_string = cs
            out.append((data, is_key))
        return out

    def close(self):
        try:
            for _ in self._cc.encode(None):
                pass
        except Exception:
            pass
        # Drop the native x264 CodecContext ref promptly. Each viewer connection opens its own encoder; if the
        # context lingers, its x264 threads/handles leak and avcodec_open2 eventually fails ("resource
        # exhaustion") over a long/reconnect-heavy session. Ref-drop frees it immediately (no cycles).
        try:
            self._cc = None
        except Exception:
            pass
