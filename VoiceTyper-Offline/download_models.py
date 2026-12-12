"""মডেল ডাউনলোড (GitHub Actions বিল্ডের সময় একবার চলে, যাতে অ্যাপ ইন্টারনেট ছাড়াই চলে)।"""
import os
import urllib.request
import zipfile

os.makedirs("models", exist_ok=True)

# প্রথমটা না পেলে বিল্ড থামবে; বাকিগুলো না পেলে বাদ যাবে
VOSK = [("vosk-model-small-en-us-0.15", True),
        ("vosk-model-en-us-0.22-lgraph", False),
        ("vosk-model-small-en-in-0.4", False)]

for name, required in VOSK:
    url = "https://alphacephei.com/vosk/models/%s.zip" % name
    try:
        print("Downloading", url)
        urllib.request.urlretrieve(url, "vosk.zip")
        with zipfile.ZipFile("vosk.zip") as z:
            z.extractall("models")
        os.remove("vosk.zip")
    except Exception as e:
        print("FAILED", name, e)
        if required:
            raise

from faster_whisper import download_model
print("Downloading whisper small")
download_model("small", output_dir=os.path.join("models", "whisper-small"))
print("Done")
