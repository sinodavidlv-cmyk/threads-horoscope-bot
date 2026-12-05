import os
import sys
import time
import random
import requests
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import errors

MODELS = ["gemini-3.8-flash", "gemini-3.6-flash"]  # 想加備援就往後加
RETRYABLE = {429, 500, 502, 503, 504}


# ---------- 1. Gemini 生成 ----------
def gen_text(client, prompt, tries_per_model=3, base_wait=15):
    last = None
    for model in MODELS:
        for i in range(tries_per_model):
            try:
                res = client.models.generate_content(model=model, contents=prompt)
                text = (res.text or "").strip()
                if not text:
                    raise ValueError("模型回傳空內容")
                return text
            except errors.APIError as e:
                last = e
                if e.code not in RETRYABLE:
                    raise  # 400/403/404 重試沒意義
                wait = min(90, base_wait * 2 ** i) + random.uniform(0, 5)
                print(f"⚠️ {model} 第{i+1}次失敗({e.code}),等 {wait:.0f} 秒")
                time.sleep(wait)
    raise last


def generate_horoscope_content():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("❌ 找不到 GEMINI_API_KEY 環境變數")
    client = genai.Client(api_key=api_key)

    tz_taiwan = timezone(timedelta(hours=8))
    today_str = datetime.now(tz_taiwan).strftime("%m/%d")

    prompt = f"""
你是一位風格活潑、精通星象的語錄型專家。
請為 Threads 社群平台撰寫一則繁體中文「今日 12 生肖配對短評總整理」。

要求：
1. 今日十二生肖三合與六合的關係，請分為人際互動,婚姻匹配與事業這三大類。
2. 開頭要有一句超吸睛的標題，並且標題開頭請用格式 "{today_str}今日十二生肖最佳配對: "。
3. 使用簡短的文字與討喜的 Emoji 排版。
4. 結尾適合當日運勢的一句話溫馨提醒。
5. 全部字數，包括符號、特殊字元都必須嚴格控制在 450 字內，排版適合手機閱讀。
"""

    # 主貼文:失敗就讓程式失敗
    main_text = gen_text(client, prompt).replace("\n\n", "\n")[:500]

    # 留言:帶入貼文內容,範例換成生肖情境
    reply_prompt = f"""
你是一位講話犀利、容易引發同感的 Threads 網友。
以下是今天的貼文:
{main_text}

請針對這則貼文寫一則 50 字以內的第一樓留言,吸引讀者互動。

規範:
1. 嚴禁吐槽貼文本身(不要說瞎編、不準、假的)。
2. 針對貼文中的生肖配對結果,做生活化情境的極端延伸,或幽默自嘲、幫特定生肖說話。
3. 必須有明確 CTA,例如 @某個朋友、留言+1、某生肖的出來承認。
4. 不要標題,直接輸出留言文字。

範例風格:
- 「屬羊的今天有桃花?求求了,希望這次是正緣,爛桃花我真的會謝 🥲 @你單身屬羊的朋友」
- 「屬鼠配屬牛是六合?我家那隻屬牛的連訊息都已讀不回,這算哪門子合 😤 @屬牛的出來說話」
"""
    try:
        reply_text = gen_text(client, reply_prompt, tries_per_model=2)[:500]
    except Exception as e:
        print(f"⚠️ 留言生成失敗,只發主貼文: {e}")
        reply_text = None

    return main_text, reply_text


# ---------- 2. Token 刷新 ----------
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


# ---------- 3. 發文 ----------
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
                print(f"🔥 成功自動在第一樓留言!Reply ID: {p['id']}")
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

    # 主貼文已成功:此後任何留言問題都不能讓程式失敗
    if reply_content:
        try:
            if not post_reply(user_id, access_token, published_id, reply_content):
                print("::warning::主貼文已發出,但留言失敗")
        except Exception as e:
            print(f"::warning::留言流程意外錯誤,主貼文已發出: {e}")

    return True


if __name__ == "__main__":
    print("🔮 [測試版本] 開始生成今日星座貼文與熱門留言...")
    content, reply_comment = generate_horoscope_content()
    print("📝 生成貼文預覽：\n" + "-" * 30 + f"\n{content}\n" + "-" * 30)
    print(f"💬 自回留言預覽：{reply_comment}")
    if not post_to_threads(content, reply_comment):
        sys.exit(1)
