import os
import re
import sys
import time
import random
import requests
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import errors

MAX_LEN = 500
RETRY_CODES = {429, 500, 502, 503, 504}
SEP = "===REPLY==="
MODELS = [m.strip() for m in (os.environ.get("GEMINI_MODELS") or
          "gemini-3.8-flash,gemini-3.6-flash").split(",") if m.strip()]


# ---------- Gemini ----------
def gen_text(client, prompt, models, deadline_sec=600):
    """輪流換模型,每輪全部失敗才睡;每日配額用完的模型直接剔除;有總時限。"""
    start = time.time()
    dead = set()
    errs = []
    rnd = 0
    while time.time() - start < deadline_sec:
        live = [m for m in models if m not in dead]
        if not live:
            break
        extra = 0
        for m in live:
            try:
                res = client.models.generate_content(model=m, contents=prompt)
                text = (res.text or "").strip()
                if text:
                    print(f"✅ 使用模型 {m}")
                    return text
                errs.append(f"{m}:empty")
            except errors.APIError as e:
                msg = str(e)
                errs.append(f"{m}:{e.code}")
                print(f"⚠️ {m} 失敗 {e.code}: {msg[:500]}")  # 印長一點才看得到 quotaId
                if e.code == 429 and "PerDay" in msg:
                    dead.add(m)          # 今天沒救了,別再浪費時間
                    continue
                if e.code not in RETRY_CODES:
                    dead.add(m)          # 404/403 等:只剔除這個模型,其他照試
                    continue
                if e.code == 429:
                    mt = re.search(r"retryDelay\W+(\d+(?:\.\d+)?)s", msg)
                    extra = max(extra, (float(mt.group(1)) + 1) if mt else 65)
            except Exception as e:       # 網路層錯誤
                errs.append(f"{m}:{type(e).__name__}")
                print(f"⚠️ {m} 例外: {e}")
        wait = max(min(120, 20 * 2 ** rnd), extra) + random.uniform(0, 5)
        rnd += 1
        if time.time() - start + wait >= deadline_sec:
            break
        print(f"⏳ 第 {rnd} 輪全部失敗,等 {wait:.0f} 秒")
        time.sleep(wait)
    raise RuntimeError(f"所有模型都失敗:{errs}")


def trim_to_limit(text, limit=MAX_LEN):
    """超過上限就在行邊界截斷,不重新呼叫 API。"""
    if len(text) <= limit:
        return text
    out = []
    for ln in text.split("\n"):
        if len("\n".join(out + [ln])) > limit:
            break
        out.append(ln)
    return "\n".join(out) if out else text[:limit]


def generate_horoscope_content():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("❌ 找不到 GEMINI_API_KEY 環境變數")
    client = genai.Client(api_key=api_key)

    tz_taiwan = timezone(timedelta(hours=8))
    today_str = datetime.now(tz_taiwan).strftime("%m/%d")

    # 一次呼叫產出「主貼文 + 留言」,中間用 SEP 分隔
    prompt = f"""
{today_str}今日十二生肖運勢:
你是一位風格活潑、精通中西星象的語錄型專家。
請依序輸出兩段內容,中間用單獨一行 {SEP} 分隔。
不要輸出「第一段」「第二段」之類的標籤,不要輸出其他說明。

【第一段:Threads 主貼文】
請撰寫一則繁體中文「今日 12 生肖運勢短評總整理」。
要求：
1. 今日十二生肖運勢與今日建議。
2. 簡短100個字元以內相關的今日生肖心理測試, 心理測試要有問有答且有趣, 每一次的測試內容要有變化。
3. 開頭要有一句超吸睛的標題並且要有生肖兩字在裡面。
4. 使用簡短的文字與討喜的 Emoji 排版。
5. 結尾適合當日運勢的一句話溫馨提醒。
6. 全部字數，包括符號、特殊字元都必須嚴格控制在 400 字內，排版適合手機閱讀。

【第二段:自回留言】
你現在換成一位講話犀利、容易引發同感的 Threads 網友。
針對你剛寫的主貼文(尤其是心理測試的選項與結果),寫一則 50 字以內的第一樓留言,吸引讀者互動。
規範：
1. 嚴禁吐槽發文本身（不要說「瞎編」、「不準」、「假的」）。
2. 針對選項結果做「生活化情境的極端延伸」,或「幽默自嘲/幫特定群體說話」。
3. 必須有明確 CTA,例如：@身邊某個朋友、留言+1、選A的出來承認。
4. 不要標題,直接輸出留言文字。
風格範例：
- 「選A的冷靜一點！遇到貓頭鷹只會被牠盯到心虛吧？求解釋！」
- 「屬羊的今天有桃花？求求了，希望這次是正緣，爛桃花我真的會謝 🥲 @你單身屬羊的朋友」
"""
    raw = gen_text(client, prompt, MODELS)

    if SEP in raw:
        main_part, reply_part = raw.split(SEP, 1)
    else:
        print("⚠️ 模型沒有輸出分隔線,視為只有主貼文")
        main_part, reply_part = raw, ""

    main_text = trim_to_limit(main_part.replace("\n\n", "\n").strip())
    if len(main_text) < 30:
        raise RuntimeError(f"主貼文過短,疑似格式錯誤: {main_text!r}")
    reply_text = reply_part.strip()[:MAX_LEN] or None
    return main_text, reply_text


# ---------- Threads ----------
def refresh_threads_token():
    token = os.environ.get("THREADS_ACCESS_TOKEN")
    url = "https://graph.threads.net/refresh_access_token"
    params = {"grant_type": "th_refresh_token", "access_token": token}
    try:
        res = requests.get(url, params=params, timeout=30).json()
        if "access_token" in res:
            print("🔄 成功刷新 Threads 長效 Token！")
            print("token 是否變了:", res["access_token"] != token,
                  "| expires_in:", res.get("expires_in"))
            return res["access_token"]
    except Exception as e:
        print(f"⚠️ Token 刷新提示: {e}")
    return token


def post_reply(user_id, access_token, parent_id, text, retries=3):
    create_url = f"https://graph.threads.net/v1.0/{user_id}/threads"
    publish_url = f"https://graph.threads.net/v1.0/{user_id}/threads_publish"
    for i in range(retries):
        try:
            time.sleep(5 + 5 * i)
            r = requests.post(create_url, data={
                "media_type": "TEXT",
                "text": text,
                "reply_to_id": parent_id,
                "access_token": access_token
            }, timeout=30).json()
            cid = r.get("id")
            if not cid:
                raise RuntimeError(f"建立留言容器失敗: {r}")
            time.sleep(5)
            p = requests.post(publish_url, data={
                "creation_id": cid,
                "access_token": access_token
            }, timeout=30).json()
            if p.get("id"):
                print(f"🔥 成功自動在第一樓留言！Reply ID: {p['id']}")
                return True
            raise RuntimeError(f"發布留言失敗: {p}")
        except Exception as e:
            print(f"⚠️ 留言第 {i+1} 次失敗: {e}")
    return False


def post_to_threads(text_content, reply_content):
    user_id = os.environ.get("THREADS_USER_ID")
    access_token = refresh_threads_token()

    create_url = f"https://graph.threads.net/v1.0/{user_id}/threads"
    res = requests.post(create_url, data={
        "media_type": "TEXT",
        "text": text_content,
        "access_token": access_token
    }, timeout=30).json()
    creation_id = res.get("id")
    if not creation_id:
        print("❌ 建立 Threads 貼文容器失敗:", res)
        return False

    print(f"✅ 主貼文容器建立成功! Container ID: {creation_id}")
    print("⏳ 等待 Meta 後端同步資料 (10秒)...")
    time.sleep(10)

    publish_url = f"https://graph.threads.net/v1.0/{user_id}/threads_publish"
    pub_res = requests.post(publish_url, data={
        "creation_id": creation_id,
        "access_token": access_token
    }, timeout=30).json()
    published_id = pub_res.get("id")
    if not published_id:
        print("❌ 發布主貼文失敗:", pub_res)
        return False

    print(f"🎉 成功自動發布貼文至 Threads! Post ID: {published_id}")

    # 主貼文已成功:之後任何留言問題都不准讓程式失敗
    if reply_content:
        try:
            if not post_reply(user_id, access_token, published_id, reply_content):
                print("::warning::主貼文已發出,但留言失敗")
        except Exception as e:
            print(f"::warning::留言流程意外錯誤,主貼文已發出: {e}")
    else:
        print("::warning::沒有留言內容,只發了主貼文")
    return True


if __name__ == "__main__":
    print("🔮 [測試版本] 開始生成今日星座貼文與熱門留言...")
    content, reply_comment = generate_horoscope_content()
    print("📝 生成貼文預覽：\n" + "-" * 30 + f"\n{content}\n" + "-" * 30)
    print(f"💬 自回留言預覽：{reply_comment}")
    if os.environ.get("DRY_RUN") == "1":
        print("DRY_RUN=1,不發送")
        sys.exit(0)
    if not post_to_threads(content, reply_comment):
        sys.exit(1)
