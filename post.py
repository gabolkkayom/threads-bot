"""
네이버 블로그 → 스레드 자동 게시 봇
- 블로그 RSS에서 아직 안 올린 글을 하나 고른다 (최신 글 우선)
- 글 본문과 사진을 가져와서, AI가 반말 스레드 글로 바꾼다
- 사진·움직이는 GIF(영상으로 변환, 최대 5개)와 함께 스레드에 올리고, 블로그 링크는 댓글로 단다
"""
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from html import unescape
from pathlib import Path

from PIL import Image

# ───────── 설정 ─────────
BLOG_ID = os.environ.get("BLOG_ID", "jenayomi")
THREADS_TOKEN = os.environ.get("THREADS_TOKEN", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
# 구글 무료 AI (앞에서부터 차례로 시도)
MODELS = [m for m in [os.environ.get("MODEL"), "gemini-flash-latest", "gemini-flash-lite-latest",
                      "gemini-2.5-flash", "gemini-2.5-flash-lite"] if m]
REPO = os.environ.get("GITHUB_REPOSITORY", "")
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"
MAX_IMAGES = 5

STATE_FILE = Path("posted.json")
IMG_DIR = Path("images")
THREADS = "https://graph.threads.net/v1.0"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148")
KST = timezone(timedelta(hours=9))

REPLY_TEMPLATES = [
    "자세한 건 여기 다 정리해놨어 👉 {link}",
    "사진 더 많은 건 블로그에! {link}",
    "가격이랑 정보는 여기 👇\n{link}",
    "궁금한 거 있으면 블로그 봐봐 {link}",
]


# ───────── 공통 ─────────
def http(url, data=None, headers=None, method=None, timeout=60):
    h = {"User-Agent": UA}
    h.update(headers or {})
    if isinstance(data, dict):
        data = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        raise RuntimeError(f"HTTP {e.code} {url.split('?')[0]}\n{body}") from None


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"posted": {}}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def git(*args):
    subprocess.run(["git", *args], check=True)


def git_push(paths, message):
    git("config", "user.name", "threads-bot")
    git("config", "user.email", "threads-bot@users.noreply.github.com")
    git("add", *paths)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    git("commit", "-m", message)
    git("push")


# ───────── 1. 블로그 글 고르기 ─────────
def fetch_rss_items():
    xml = http(f"https://rss.blog.naver.com/{BLOG_ID}.xml")
    root = ET.fromstring(xml)
    items = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "") + " " + (it.findtext("guid") or "")
        m = re.search(r"/(\d{9,})", link)
        if not m:
            continue
        items.append({
            "log_no": m.group(1),
            "title": unescape(it.findtext("title") or "").strip(),
            "link": f"https://blog.naver.com/{BLOG_ID}/{m.group(1)}",
        })
    return items  # RSS는 최신 글이 위에 옴


def pick_post(state):
    for item in fetch_rss_items():
        if item["log_no"] not in state["posted"]:
            return item
    return None


# ───────── 2. 본문 + 사진 가져오기 ─────────
def fetch_post(log_no):
    url = f"https://m.blog.naver.com/PostView.naver?blogId={BLOG_ID}&logNo={log_no}"
    page = http(url, headers={"Referer": "https://m.blog.naver.com/"}).decode("utf-8", "ignore")

    body = page
    i = body.find("se-main-container")
    if i > 0:
        body = body[i:]

    # 사진 주소 모으기 (스티커·프로필·지도 제외)
    urls, seen = [], set()
    for m in re.finditer(r'https://(?:postfiles|mblogthumb-phinf|blogfiles)\.pstatic\.net/[^"\'\s<>?]+', body):
        u = m.group(0)
        key = u.split("/", 3)[-1]
        if key in seen:
            continue
        seen.add(key)
        urls.append(u)

    # 글자만 남기기
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</p>|</div>", "\n", text, flags=re.I)
    text = unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[ \t\u200b]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:4000], urls


def ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def gif_to_mp4(raw, path):
    """움직이는 GIF를 무음 MP4 영상으로 (너무 짧으면 3초 넘게 반복)"""
    img = Image.open(io.BytesIO(raw))
    frames = getattr(img, "n_frames", 1)
    total_ms = 0
    for i in range(frames):
        img.seek(i)
        total_ms += img.info.get("duration", 100) or 100
    loops = max(0, -(-3000 // max(total_ms, 1)) - 1)  # 3초 이상이 되도록 반복 횟수
    src = path.with_suffix(".gif")
    src.write_bytes(raw)
    vf = (f"loop=loop={loops}:size={frames}:start=0,"
          "scale='min(1080,iw)':-2,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p")
    subprocess.run([ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(src), "-vf", vf,
                    "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-movflags", "+faststart", "-an", str(path)], check=True)
    src.unlink()


def download_media(urls, log_no):
    """사진은 JPG로, 움직이는 GIF는 무음 MP4 영상으로 바꿔 images/ 폴더에 저장"""
    IMG_DIR.mkdir(exist_ok=True)
    saved = []  # (경로, "IMAGE" 또는 "VIDEO")
    for u in urls:
        if len(saved) >= MAX_IMAGES:
            break
        try:
            ref = {"Referer": "https://m.blog.naver.com/"}
            raw = http(u + "?type=w966", headers=ref)
            img = Image.open(io.BytesIO(raw))
            if min(img.size) < 300:  # 아이콘·작은 그림은 건너뜀
                continue
            animated = getattr(img, "n_frames", 1) > 1
            if not animated and u.lower().endswith(".gif"):
                try:  # 줄인 GIF가 멈춰 있으면 원본으로 다시
                    raw2 = http(u, headers=ref)
                    if getattr(Image.open(io.BytesIO(raw2)), "n_frames", 1) > 1:
                        raw, animated = raw2, True
                except Exception:
                    pass
            n = len(saved) + 1
            if animated:
                path = IMG_DIR / f"{log_no}_{n}.mp4"
                gif_to_mp4(raw, path)
                saved.append((path, "VIDEO"))
            else:
                img.seek(0)
                img = img.convert("RGB")
                if img.width > 1440:
                    img = img.resize((1440, int(img.height * 1440 / img.width)))
                path = IMG_DIR / f"{log_no}_{n}.jpg"
                img.save(path, "JPEG", quality=88)
                saved.append((path, "IMAGE"))
        except Exception as e:
            print(f"  사진 건너뜀: {u[:60]}... ({e})")
    return saved


# ───────── 3. AI로 스레드 글 쓰기 ─────────
PROMPT = """너는 스레드(Threads)에 글 올리는 20~30대 여행 좋아하는 사람이야.
아래 네이버 블로그 글을 보고, 스레드에 올릴 짧은 글을 써줘.

[규칙]
- 친구한테 말하듯 반말. 카톡 보내는 느낌으로 툭툭.
- 첫 줄은 스크롤 멈추게 하는 한 마디 (공감 가는 질문, 놀람, 혼잣말 등).
- 전체 2~4줄, 200자 이내. 정보는 제일 흥미로운 것 1~2개만 (나머지는 블로그에 있으니까).
- 마지막 줄은 댓글 달고 싶어지는 가벼운 질문으로 끝내 (예: "너넨 어디 가봤어?", "이거 나만 몰랐어?").
- 문장 끝에 마침표 찍지 마. "~있대", "~줄어듦", "~딱이야" 처럼 자연스럽게.
- 이모지는 0~2개만.
- 광고·홍보 말투 절대 금지 ("지금 예약하세요", "마감 임박", "여기 어때?" 같은 거 X).
- 블로그 글에 직접 다녀왔다는 내용이 확실히 없으면, 가본 척하지 말고 "이런 데 있대", "찾아봤는데" 같은 느낌으로.
- 가격·날짜 같은 숫자는 블로그에 있는 것만, 확실한 것만. 애매하면 숫자 빼.
- 링크, 해시태그, "블로그 참고" 같은 말은 넣지 마 (링크는 댓글로 따로 달 거야).
- 글만 출력해. 설명이나 따옴표 붙이지 마.

[블로그 제목]
{title}

[블로그 본문]
{body}
"""


def ask_gemini(model, payload):
    raw = http(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=json.dumps(payload).encode(),
        headers={"x-goog-api-key": GEMINI_KEY, "content-type": "application/json"},
        method="POST",
        timeout=120,
    )
    return json.loads(raw)["candidates"][0]["content"]["parts"]


def write_threads_text(title, body):
    payload = {
        "contents": [{"parts": [{"text": PROMPT.format(title=title, body=body)}]}],
        "generationConfig": {"temperature": 0.9, "maxOutputTokens": 4096},
    }
    # AI가 바쁘면 잠깐 쉬었다 다시, 그래도 안 되면 다른 무료 모델로
    parts, last_err = None, None
    for model in dict.fromkeys(MODELS):
        for attempt in range(3):
            try:
                parts = ask_gemini(model, payload)
                print(f"  AI 모델: {model}")
                break
            except Exception as e:
                last_err = e
                code = re.search(r"HTTP (\d+)", str(e))
                code = code.group(1) if code else ""
                print(f"  AI 실패 ({model}, {code or e}) → 다시 시도")
                if code in ("404", "400", "403"):
                    break  # 이 모델은 못 씀 → 다음 모델
                time.sleep(20 * (attempt + 1))
        if parts:
            break
    if not parts:
        raise RuntimeError(f"AI 글쓰기 실패: {last_err}")
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip().strip('"')
    if len(text) > 480:  # 스레드 글자 제한 500자
        cut = text[:480]
        text = cut[: cut.rfind("\n")] if "\n" in cut else cut
    return text


# ───────── 4. 스레드에 올리기 ─────────
def th(path, params=None, method="POST"):
    params = dict(params or {})
    params["access_token"] = THREADS_TOKEN
    if method == "GET":
        return json.loads(http(f"{THREADS}/{path}?{urllib.parse.urlencode(params)}"))
    return json.loads(http(f"{THREADS}/{path}", data=params, method="POST"))


def wait_ready(container_id):
    for _ in range(60):  # 영상은 처리 시간이 좀 걸림
        r = th(container_id, {"fields": "status,error_message"}, method="GET")
        if r.get("status") == "FINISHED":
            return
        if r.get("status") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"스레드 준비 실패: {r}")
        time.sleep(5)
    raise RuntimeError("스레드 준비 시간 초과")


def publish(container_id):
    wait_ready(container_id)
    return th("me/threads_publish", {"creation_id": container_id})["id"]


def wait_public(url):
    for _ in range(20):
        try:
            http(url, method="HEAD", timeout=20)
            return
        except Exception:
            time.sleep(5)
    raise RuntimeError(f"사진 주소가 안 열려요 (저장소가 공개(Public)인지 확인): {url}")


def media_params(url, kind):
    if kind == "VIDEO":
        return {"media_type": "VIDEO", "video_url": url}
    return {"media_type": "IMAGE", "image_url": url}


def post_to_threads(text, media, link):
    """media: [(공개 주소, "IMAGE"/"VIDEO"), ...]"""
    if not media:
        cid = th("me/threads", {"media_type": "TEXT", "text": text})["id"]
    elif len(media) == 1:
        cid = th("me/threads", {**media_params(*media[0]), "text": text})["id"]
    else:
        children = []
        for url, kind in media:
            c = th("me/threads", {**media_params(url, kind), "is_carousel_item": "true"})["id"]
            wait_ready(c)
            children.append(c)
        cid = th("me/threads", {"media_type": "CAROUSEL", "children": ",".join(children), "text": text})["id"]
    post_id = publish(cid)
    print(f"✅ 게시 완료: {post_id}")

    time.sleep(10)
    reply = random.choice(REPLY_TEMPLATES).format(link=link)
    rid = th("me/threads", {"media_type": "TEXT", "text": reply, "reply_to_id": post_id})["id"]
    publish(rid)
    print("✅ 링크 댓글 완료")
    return post_id


# ───────── 실행 ─────────
def main():
    state = load_state()
    item = pick_post(state)
    if not item:
        print("새로 올릴 블로그 글이 없어요. 오늘은 쉬어요 😴")
        return

    print(f"📌 고른 글: {item['title']} ({item['link']})")
    body, img_urls = fetch_post(item["log_no"])
    print(f"  본문 {len(body)}자, 사진 후보 {len(img_urls)}장")

    text = write_threads_text(item["title"], body)
    print("─── 스레드 글 ───\n" + text + "\n────────────────")

    media = download_media(img_urls, item["log_no"])
    n_video = sum(1 for _, k in media if k == "VIDEO")
    print(f"  올릴 사진 {len(media) - n_video}장, 움직이는 영상(GIF) {n_video}개")

    if DRY_RUN:
        print("🧪 연습 모드라서 실제로는 안 올렸어요.")
        return

    public = []
    if media:
        git_push([str(p) for p, _ in media], f"사진 추가: {item['log_no']}")
        public = [(f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{p.as_posix()}", k) for p, k in media]
        for u, _ in public:
            wait_public(u)

    post_id = post_to_threads(text, public, item["link"])

    state["posted"][item["log_no"]] = {
        "title": item["title"],
        "threads_id": post_id,
        "date": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
    }
    save_state(state)
    git_push([str(STATE_FILE)], f"게시 기록: {item['title'][:30]}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"❌ 오류: {e}")
        sys.exit(1)
