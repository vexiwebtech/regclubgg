import json
from pathlib import Path
import unittest
from native_codec import FrameDecoder,DecodeError,FSM,reverse_state
from club_native_decoder import decode_packet,parse_message

FIXTURES=Path(__file__).parent/"fixtures/club_join_capture.json"


class NativeCodecTests(unittest.TestCase):
    def test_real_startup_frame_padding_and_checksum(self):
        wire=bytes.fromhex("7c033254fb74acd641a955c6efbe675b2487ad7eab849fd4")
        decoder=FrameDecoder()
        self.assertEqual([],decoder.feed(wire[:7]))
        frames=decoder.feed(wire[7:])
        self.assertEqual(1,len(frames))
        self.assertEqual(bytes.fromhex("0a0000ff01000000"),frames[0][:8])

    def test_checksum_damage_is_not_decoded(self):
        wire=bytearray.fromhex("7c033254fb74acd641a955c6efbe675b2487ad7eab849fd4")
        wire[-1]^=1
        decoder=FrameDecoder()
        with self.assertRaises(DecodeError):decoder.feed(wire)
        with self.assertRaises(DecodeError):decoder.feed(b"")

    def test_real_captured_join_response(self):
        fixtures=json.loads(FIXTURES.read_text())
        for fixture in fixtures:
            messages=decode_packet(bytes.fromhex(fixture["ciphertext_hex"]))
            self.assertEqual(1,len(messages))
            event=messages[0]
            self.assertTrue(event["checksum_valid"])
            if fixture["expected_low"]==1042:
                self.assertEqual("924529",event["fields"]["club_code"])
                self.assertEqual(137192,event["fields"]["club_no"])
                self.assertEqual("6206-0428",event["fields"]["referrer_user_id"])
            elif fixture["expected_low"]==1051:
                self.assertEqual(137192,event["fields"]["club_no"])
                self.assertNotIn("memo",event["fields"])
            elif fixture["expected_low"]==1052:
                self.assertEqual({"err_cd":0,"is_auto_approve":True},event["fields"])

    def test_corrupted_captured_response_is_rejected(self):
        fixture=json.loads(FIXTURES.read_text())[-1]
        data=bytearray.fromhex(fixture["ciphertext_hex"])
        data[-1]^=64
        self.assertEqual([],decode_packet(data))

    def test_reverse_state_matches_native_recurrence(self):
        fsm=FSM()
        for i in range(4):
            original=fsm.states[i]
            fsm.advance(i)
            self.assertEqual(original,reverse_state(fsm.states[i],i))


class NativeCaptureRegressionTests(unittest.TestCase):
    def make_capture(self, include_response=True, duplicate_request=False):
        from test_tcp_streams import capture,frame
        fixtures=json.loads(FIXTURES.read_text())
        frames=[]
        server_seq=100
        client_seq=500
        for event in fixtures:
            if event["expected_low"]==1052 and not include_response:continue
            wire=bytes.fromhex(event["ciphertext_hex"])
            if event["direction"]=="server":
                frames.append(frame(7010,40000,server_seq,wire))
                server_seq+=len(wire)
            else:
                frames.append(frame(40000,7010,client_seq,wire))
                client_seq+=len(wire)
                if duplicate_request:
                    frames.append(frame(40000,7010,client_seq,wire))
                    client_seq+=len(wire)
        return capture(frames)

    def verdict(self, data,club="924529"):
        from club_native_decoder import decode_capture
        from join_verification import JoinVerifier
        events=decode_capture(data,"regression",club,True)
        verifier=JoinVerifier(club,"regression",0,[0])
        for event in events:verifier.feed(event)
        return verifier.result(),events

    def test_actual_search_request_response_confirms_requested_club(self):
        result,events=self.verdict(self.make_capture())
        self.assertTrue(result["verified"])
        self.assertEqual("confirmed",result["verification_status"])
        self.assertEqual("924529",events[-1]["club_code"])
        self.assertEqual(137192,events[-1]["fields"]["club_no"])

    def test_missing_reply_or_wrong_club_stays_unconfirmed(self):
        self.assertFalse(self.verdict(self.make_capture(False))[0]["verified"])
        self.assertFalse(self.verdict(self.make_capture(),"999999")[0]["verified"])

    def test_ambiguous_zero_request_id_cannot_confirm(self):
        result,_=self.verdict(self.make_capture(duplicate_request=True))
        self.assertFalse(result["verified"])

    def test_unvalidated_build_cannot_confirm(self):
        from club_native_decoder import decode_capture
        from join_verification import JoinVerifier
        events=decode_capture(self.make_capture(),"regression","924529",False)
        verifier=JoinVerifier("924529","regression",0,[0])
        for event in events:verifier.feed(event)
        self.assertFalse(verifier.result()["verified"])
