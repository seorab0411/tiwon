import os, time
from dotenv import load_dotenv
from google import genai

load_dotenv()
client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip())
for name in ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash",
             "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"]:
    t = time.time()
    try:
        r = client.models.generate_content(model=name, contents="안녕이라고만 답해")
        print(f"[성공] {name} ({time.time()-t:.1f}초): {r.text.strip()[:20]}")
    except Exception as e:
        print(f"[실패] {name} ({time.time()-t:.1f}초): {str(e)[:60]}")