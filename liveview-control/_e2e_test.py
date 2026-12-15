import os, time, uuid, asyncio, json
import jwt
from websockets.asyncio.client import connect

SECRET = os.environ["LIVEVIEW_JWT_SECRET"]
URL = "wss://grateful-scene-deserve-underlying.trycloudflare.com"
now = int(time.time())
tok = jwt.encode({
    "iss":"herologic-dashboard","aud":"hl-live","sub":"ed706b42-test",
    "animator_id":"fd457b60-e72e-4ec6-957e-89da97eb1d14","box":"registration",
    "iat":now,"exp":now+60,"jti":str(uuid.uuid4())
}, SECRET, algorithm="HS256")

async def main():
    try:
        async with connect(URL, subprotocols=["hl-live.v1","hl-live.jwt."+tok], open_timeout=20) as ws:
            print("CONNECTED subprotocol=", ws.subprotocol)
            got_hello=False; frames=0; blanks=0
            try:
                for _ in range(8):
                    msg = await asyncio.wait_for(ws.recv(), timeout=6)
                    if isinstance(msg, (bytes,bytearray)):
                        frames+=1; print("JPEG frame bytes=", len(msg))
                    else:
                        d=json.loads(msg); print("TEXT", d.get("type"), d)
                        if d.get("type")=="hello": got_hello=True
                        if d.get("type")=="blank": blanks+=1
            except asyncio.TimeoutError:
                print("(recv timeout)")
            print(f"RESULT hello={got_hello} jpeg_frames={frames} blanks={blanks}")
    except Exception as e:
        print("ERROR", type(e).__name__, e)

asyncio.run(main())
