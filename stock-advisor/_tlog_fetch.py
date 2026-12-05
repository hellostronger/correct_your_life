import time, requests

t = time.time()
try:
    r = requests.get("http://127.0.0.1:8686/api/t/log?days=7", timeout=600,
                     proxies={"http": None, "https": None})
    with open(r"D:\correct_your_life\stock-advisor\_tlog_out.json", "w", encoding="utf-8") as f:
        f.write(r.text)
    print("OK", r.status_code, round(time.time() - t, 1), len(r.text))
except Exception as e:
    print("ERR", type(e).__name__, e, round(time.time() - t, 1))
