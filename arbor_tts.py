# /// script
# requires-python = ">=3.11"
# dependencies = ["curl_cffi>=0.7", "starlette>=0.37", "uvicorn>=0.30"]
# ///
"""ChatGPT Read Aloud voice (Arbor = internal id `fathom`) behind an OpenAI-compatible endpoint.

ChatGPT only voices assistant messages, so every chunk of text is sent to a throwaway chat
with a "repeat verbatim" prompt, the reply is synthesized with /backend-api/synthesize and
the chat is deleted. No browser: TLS is impersonated with curl_cffi, proof-of-work is solved here.

    POST /v1/audio/speech  {"input": "...", "voice": "arbor", "response_format": "mp3", "spell_numbers": false}
"""
import asyncio, base64, contextlib, hashlib, json, logging, os, random, re, sys, time, uuid
from curl_cffi.requests import AsyncSession
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

B = "https://chatgpt.com"
CRED = os.path.expanduser(os.environ.get("ARBOR_CREDS", "~/.config/chatgpt-arbor/creds.json"))
API_KEY = os.environ.get("ARBOR_TTS_KEY")
VOICES = {"arbor": "fathom", "spruce": "orbit", "sol": "glimmer"}
FORMATS = {"mp3", "aac", "opus"}
CHUNK = 1200
PROMPT = ("Повтори дословно, без изменений и без комментариев, текст между тегами. "
          "Выведи только сам текст.\n<text>\n{}\n</text>")
# Read Aloud stumbles over digits ("0.1.2", "24.10", "№ 482", "1.") and drones through long IDs
# (UUIDs, commit hashes, 19-digit order numbers), so with spell_numbers we shorten IDs first and
# let the chat rewrite numbers and placeholders into natural speech.
SPELL_PROMPT = (
    "Repeat the text between the tags verbatim, without comments. Do not skip sentences, summarize, "
    "add anything, or translate. Keep acronyms like API, PR, USDT, TRC as written (do not spell out "
    "their letters phonetically). Apply only these speech adaptations in the language of the "
    "surrounding sentence (English words in an English sentence, Russian words in the right gender "
    "and case in a Russian sentence):\n"
    "1. Numbers and symbols: write out as words every number and every currency or unit sign, even "
    "with no number next to it (₽, $, €, %, №, ~). English examples: \"15 min\" — \"fifteen minutes\"; "
    "\"at 14:30\" — \"at two thirty pm\"; \"$5\" — \"five dollars\"; \"PR #440\" — \"PR four hundred "
    "forty\"; version \"0.1.2\" — \"zero one two\". Russian examples: «1. Названия» — «Первое. "
    "Названия»; «22.10» — «двадцать второе октября»; «в 21:00» — «в девять вечера»; «2,5–3 кВт» — "
    "«два с половиной — три киловатта»; «7500 ₽» — «семь с половиной тысяч рублей»; «знак ₽» — "
    "«знак рубля»; «Opus 5.5» — «Opus пять и пять»; видеокарта «3070» — «тридцать семьдесят»; "
    "«~1800px» — «около тысячи восьмисот пикселей».\n"
    "2. Shortened numeric tails marked with «…» (like «…48 12», «…00 17», «…893»): read the exact "
    "digits after «…» as short digit pairs prefixed with «на» (do not repeat «на» if «на» is already "
    "right before it), or in English «ending in». Examples: «ордер …48 12» — «ордер на сорок восемь "
    "двенадцать»; «счёт …03 37» — «счёт на ноль три тридцать семь»; «сделка …00 17» — «сделка на "
    "ноль ноль семнадцать»; «на …68 00 и …50 40» — «на шестьдесят восемь ноль ноль и пятьдесят сорок»; "
    "«квитанция …893» — «квитанция на восемьсот девяносто три»; \"deal …99 56\" — \"deal ending in "
    "ninety-nine fifty-six\".\n"
    "3. Placeholders marked «<ID>» (an omitted UUID, commit hash, wallet address, or random token): "
    "never read «<ID>» aloud. Omit it cleanly — together with any dangling preposition right before it "
    "(like «at <ID>») — when the surrounding phrase already makes sense («по заявке <ID> на 10 000 ₽» — "
    "«по заявке на десять тысяч рублей»; «возвраты <ID> (5 000 → 0 ₽)» — «возвраты на пять тысяч в "
    "ноль рублей»; \"Reviewed PR #440 at <ID>.\" — \"Reviewed PR four hundred forty.\"). When omitting "
    "it leaves a hole, say «из текста» / «в тексте» (English: \"in the text\" / \"from the text\"), or "
    "«Первая … Вторая …» (\"The first … The second …\") when several «<ID>» start sentences («на адрес "
    "<ID>» — «на адрес из текста»; «итоговый коммит <ID>» — «итоговый коммит в тексте»; «<ID> на "
    "5 000 ₽. <ID> на 3 000 ₽.» — «Первая на пять тысяч рублей. Вторая на три тысячи рублей.»).\n"
    "No bare numbers in digits, «<ID>», or «…» before numbers may remain; only digits inside short "
    "names like t3-voice or Qwen3 may stay. Output only the text itself."
    "\n<text>\n{}\n</text>"
)
HEX = r"(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]"
UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
HEX_HASH = rf"{HEX}{{7,40}}(?:\.\.{HEX}{{7,40}})?"
ALNUM_ID = r"(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{16,}"
PAREN_ONLY_ID = re.compile(rf"\s*\(\s*(?:{UUID_RE}|{HEX_HASH})\s*\)", re.I)
PAREN_TRAIL_ID = re.compile(rf",\s*(?:{UUID_RE}|{HEX_HASH})(?=\s*\))", re.I)
PAREN_LEAD_ID = re.compile(rf"(?<=\()\s*(?:{UUID_RE}|{HEX_HASH})\s*,\s*", re.I)
HEX_PREFIX = re.compile(rf"\b{HEX}{{8,}}_(?=[a-z])", re.I)
BOT_DIGITS = re.compile(r"@([A-Za-z][A-Za-z0-9-]*)_\d{6,}_bot\b")
OPAQUE_ID = re.compile(rf"\b(?:{UUID_RE}|{ALNUM_ID}|{HEX_HASH})\b", re.I)
PHONE_RE = re.compile(r"(?<!\w)(?<!\d\.)(?:\+\d[\d\s()-]{8,16}\d|\b8[\s-]\(?\d{3}\)?[\s-]\d{3}[\s-]?\d{2}[\s-]?\d{2})(?!\w)(?!\.\d)")
RECEIPT_RE = re.compile(r"\b\d+(?:-\d+){3,}\b")
LONG_NUM = re.compile(r"(?<![A-Za-zА-Яа-яёЁ0-9])(?<!\d[.,])[-#№]?\d{6,}(?![A-Za-zА-Яа-яёЁ0-9])(?![.,]\d)")
UNIT_AFTER = re.compile(
    r"^\s*(?:[₽$€£¥%]|(?:руб|коп|тыс|млн|млрд|usdt|usd|eur|btc|eth|trx|ton|мс|ms|сек|мин|час|px|кб|мб|гб|kb|mb|gb|байт|bytes|строк|файлов|чеков|заявок|записей|тестов|tests|rows|items|chars|symbols)\b)",
    re.I,
)
CHAT_LOG = os.path.expanduser("~/.local/share/arbor-tts/chats.jsonl")
log = logging.getLogger("arbor")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


class ChatGPT:
    def __init__(self):
        self.c = json.load(open(CRED))
        self.c.setdefault("dev", str(uuid.uuid4()))
        # Cloudflare challenges some fingerprints (curl_cffi's default "chrome" = 131, and 152 since
        # 2026-11-14); /api/auth/session then answers an HTML page. Pin one that passes.
        self.s = AsyncSession(impersonate="chrome151", timeout=120)
        for k, v in self.c.get("cookies", {"__Secure-next-auth.session-token": self.c.get("s")}).items():
            self.s.cookies.set(k, v, domain="chatgpt.com")
        self.sem = asyncio.Semaphore(2)
        self.lock = asyncio.Lock()

    def save(self):
        self.c["cookies"] = {c.name: c.value for c in self.s.cookies.jar if "chatgpt.com" in c.domain}
        tmp = CRED + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.c, f)
        os.replace(tmp, CRED)

    def token_days_left(self):
        p = json.loads(base64.urlsafe_b64decode(self.c["a"].split(".")[1] + "=="))
        return (p["exp"] - time.time()) / 86400

    async def ensure_token(self):
        """/api/auth/session keeps returning the old access token until it expires, so the
        12-hour refresher can't renew it in advance: renew it here once it has run out."""
        async with self.lock:
            if self.token_days_left() < 60 / 86400:
                await self.refresh()

    async def refresh(self):
        r = await self.s.get(B + "/api/auth/session", headers={"Referer": B + "/"})
        if "json" not in r.headers.get("content-type", ""):
            raise RuntimeError(f"session refresh failed: {r.status_code} {r.headers.get('cf-mitigated') or r.text[:200]}")
        j = r.json()
        if not j.get("accessToken"):
            raise RuntimeError(f"session refresh failed: {r.status_code} {str(j)[:200]}")
        self.c["a"] = j["accessToken"]
        self.save()
        log.info("refreshed: token %.1f days, session until %s", self.token_days_left(), j.get("expires"))

    def h(self, **extra):
        h = {"Authorization": "Bearer " + self.c["a"], "Origin": B, "Referer": B + "/",
             "oai-language": "ru-RU", "oai-device-id": self.c["dev"]}
        h.update(extra)
        return h

    def _pow_config(self):
        return [4000, time.strftime("%a %b %d %Y %H:%M:%S GMT+0300 (Moscow Standard Time)"), 4294705152, 0,
                self.c["ua"], B + "/backend-api/sentinel/sdk.js", None, "ru-RU", "ru-RU,ru,en-US,en", 0,
                "webdriver−false", "location", "window", time.perf_counter() * 1000, str(uuid.uuid4()), "",
                16, time.time() * 1000]

    def _solve(self, seed, diff):
        cfg, t0 = self._pow_config(), time.time()
        for i in range(3_000_000):
            cfg[3], cfg[9] = i, round((time.time() - t0) * 1000)
            b = base64.b64encode(json.dumps(cfg, separators=(",", ":")).encode()).decode()
            if hashlib.sha3_512((seed + b).encode()).hexdigest()[: len(diff)] <= diff:
                return b
        raise RuntimeError("proof of work not solved")

    async def _requirements(self):
        p = "gAAAAAC" + await asyncio.to_thread(self._solve, str(random.random()), "0fffff")
        r = await self._json("POST", B + "/backend-api/sentinel/chat-requirements",
                             headers={"Content-Type": "application/json"}, json={"p": p})
        j = r.json()
        if "token" not in j:
            raise RuntimeError(f"chat-requirements {r.status_code}: {r.text[:300]}")
        hd = {"openai-sentinel-chat-requirements-token": j["token"]}
        pw = j.get("proofofwork") or {}
        if pw.get("required"):
            hd["openai-sentinel-proof-token"] = "gAAAAAB" + await asyncio.to_thread(self._solve, pw["seed"], pw["difficulty"])
        return hd

    async def _ask(self, text, prompt):
        hd = self.h(**{"Content-Type": "application/json", "Accept": "text/event-stream"}, **await self._requirements())
        body = {"action": "next", "parent_message_id": "client-created-root", "model": "auto",
                "messages": [{"id": str(uuid.uuid4()), "author": {"role": "user"}, "create_time": time.time(),
                              "content": {"content_type": "text", "parts": [prompt.format(text)]}, "metadata": {}}],
                "timezone_offset_min": -180, "conversation_mode": {"kind": "primary_assistant"},
                "force_paragen": False, "supports_buffering": True, "system_hints": []}
        r = await self.s.post(B + "/backend-api/f/conversation", headers=hd, json=body)
        if r.status_code != 200:
            raise RuntimeError(f"conversation {r.status_code}: {r.text[:300]}")
        cid = None
        for line in r.text.splitlines():
            if line.startswith("data: {"):
                cid = json.loads(line[6:]).get("conversation_id", cid)
        c = (await self._json("GET", f"{B}/backend-api/conversation/{cid}")).json()
        replies = [(k, n["message"]["content"]["parts"][0]) for k, n in c["mapping"].items()
                   if n.get("message") and n["message"]["author"]["role"] == "assistant"
                   and n["message"]["content"].get("content_type") == "text" and n["message"]["content"]["parts"][0]]
        if not replies:
            raise RuntimeError("no assistant reply")
        return cid, *replies[-1]

    async def _json(self, method, url, **kw):
        """Request a JSON resource; ChatGPT sometimes answers 503 "reached concurrency limit" in plain text."""
        hd = self.h(**kw.pop("headers", {}))
        for attempt in range(6):
            r = await self.s.request(method, url, headers=hd, **kw)
            if r.status_code < 500 and "json" in r.headers.get("content-type", ""):
                return r
            log.warning("%s %s: %s %r, retrying", method, url.split("/backend-api/")[-1], r.status_code, r.text[:100])
            await asyncio.sleep(1 + attempt)
        raise RuntimeError(f"{method} {url}: {r.status_code}: {r.text[:200]}")

    async def prepare(self, text, spell_numbers=False):
        """Create an assistant message that says `text`; returns (conversation_id, message_id).
        With spell_numbers long IDs are shortened and numbers are written as words."""
        prepared = shorten_ids(text) if spell_numbers else text
        async with self.sem:
            for attempt in range(2):
                cid, mid, said = await self._ask(prepared, SPELL_PROMPT if spell_numbers else PROMPT)
                ok = spelled(said, prepared) if spell_numbers else norm(said) == norm(text)
                log_chat(text, said, ok, spell_numbers, attempt)
                if ok or attempt:
                    if not ok:
                        log.warning("not %s: %r -> %r", "spelled" if spell_numbers else "verbatim",
                                    text[:80], said[:80])
                    if not (spell_numbers and russified(said, prepared)):
                        return cid, mid
                await self.delete(cid)
            # English text came back with Russian in it twice: read it as written instead
            cid, mid, _ = await self._ask(text, PROMPT)
            return cid, mid

    async def synth(self, cid, mid, voice, fmt):
        url = f"{B}/backend-api/synthesize?message_id={mid}&conversation_id={cid}&voice={voice}&format={fmt}"
        for attempt in range(6):
            r = await self.s.get(url, headers=self.h(), stream=True)
            if r.status_code < 500:
                break
            log.warning("synthesize: %s %r, retrying", r.status_code, (await r.acontent())[:100])
            await asyncio.sleep(1 + attempt)
        if r.status_code != 200:
            raise RuntimeError(f"synthesize {r.status_code}: {(await r.acontent())[:200]}")
        async for ch in r.aiter_content():
            yield ch

    async def delete(self, cid):
        await self.s.patch(f"{B}/backend-api/conversation/{cid}",
                           headers=self.h(**{"Content-Type": "application/json"}), json={"is_visible": False})


def log_chat(text, said, ok, spell_numbers, attempt):
    """Every text sent to the chat and the reply that gets voiced, to check later what was read aloud."""
    record = {"time": time.time(), "sent": text, "said": said, "passed": ok, "spell_numbers": spell_numbers,
              "attempt": attempt}
    try:
        os.makedirs(os.path.dirname(CHAT_LOG), exist_ok=True)
        with open(CHAT_LOG, "a") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        log.warning("chat log: %s", e)


def norm(t):
    return re.sub(r"\s+", " ", t).strip().strip("«»\"").strip()


def letters(t):
    return re.sub(r"[^a-zа-яё]", "", t.lower())


def tail4(digits):
    return f"…{digits[-4:-2]} {digits[-2:]}"


def shorten_ids(text):
    """Shorten long numeric IDs to their exact last 4 digits and mark opaque IDs (UUIDs, hashes,
    random tokens) for ChatGPT to omit or smooth into speech, without touching quantities."""
    text = PAREN_ONLY_ID.sub("", text)
    text = PAREN_TRAIL_ID.sub("", text)
    text = PAREN_LEAD_ID.sub("", text)
    text = HEX_PREFIX.sub("", text)
    text = BOT_DIGITS.sub(r"@\1_bot", text)
    text = OPAQUE_ID.sub("<ID>", text)

    def repl_phone(m):
        d = re.sub(r"\D", "", m.group(0))
        return tail4(d) if len(d) >= 10 else m.group(0)

    def repl_receipt(m):
        parts = m.group(0).split("-")
        last = parts[-1]
        return f"…{last}" if 3 <= len(last) <= 4 else tail4("".join(parts))

    def repl_num(m):
        if UNIT_AFTER.match(text[m.end():]):
            return m.group(0)
        return tail4(re.sub(r"\D", "", m.group(0)))

    text = PHONE_RE.sub(repl_phone, text)
    text = RECEIPT_RE.sub(repl_receipt, text)
    text = LONG_NUM.sub(repl_num, text)
    return text


NAME_TOKEN = re.compile(r"[a-zа-яё0-9]+(?:[._+-][a-zа-яё0-9]+)*", re.I)


def spelled(said, text):
    """A rewrite keeps every word of `text`, only grows where numbers became words, leaves no bare
    numbers or placeholders (digits inside names like t3-voice, pixel-6, or qemu-x86_64 may stay),
    and adds no Russian to English."""
    words = letters(re.sub(r"\S*\d\S*|<ID>", " ", text))
    # Ignore digits inside identifier/name tokens that contain letters (e.g. qemu-x86_64, gpt-6.2-sol, N+1).
    without_names = NAME_TOKEN.sub(lambda m: " " if re.search(r"[a-zа-яё]", m.group(0), re.I) else m.group(0), said)
    bare = re.search(r"(?<![a-zа-яё\d])\d+(?![a-zа-яё\d])", without_names, re.I)
    leftover = re.search(r"<ID>|…\s*\d", said)
    return (not bare and not leftover and not russified(said, text)
            and len(words) * 0.8 <= len(letters(said)) <= len(letters(text)) + 40 * len(re.findall(r"\d+", text)) + 40)


def russified(said, text):
    """The chat sometimes writes the numbers of an English text in Russian, and the voice switches to Russian."""
    return not re.search(r"[а-яё]", text, re.I) and bool(re.search(r"[а-яё]", said, re.I))


def chunks(text):
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?…])\s+|\n{2,}", text.strip()):
        if cur and len(cur) + len(sent) + 1 > CHUNK:
            parts.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    return parts + [cur] if cur else parts


gpt: ChatGPT


async def speech(req: Request):
    if API_KEY and req.headers.get("authorization") != f"Bearer {API_KEY}":
        return JSONResponse({"error": "unauthorized"}, 401)
    j = await req.json()
    text = (j.get("input") or "").strip()
    voice = VOICES.get(j.get("voice", "arbor"), j.get("voice", "fathom"))
    fmt = j.get("response_format", "mp3")
    spell = bool(j.get("spell_numbers"))
    if not text or fmt not in FORMATS:
        return JSONResponse({"error": f"need input; response_format one of {sorted(FORMATS)}"}, 400)
    try:
        await gpt.ensure_token()
    except Exception as e:
        log.error("speech failed: %s", e)
        return JSONResponse({"error": str(e)}, 502)
    jobs = [asyncio.create_task(gpt.prepare(p, spell)) for p in chunks(text)]
    try:  # fail with an error status before the 200 goes out, not with a cut stream
        await asyncio.shield(jobs[0])
    except Exception as e:
        for job in jobs:
            job.cancel()
        log.error("speech failed: %s", e)
        return JSONResponse({"error": str(e)}, 502)

    async def stream():
        try:
            for job in jobs:
                cid, mid = await job
                try:
                    async for ch in gpt.synth(cid, mid, voice, fmt):
                        yield ch
                finally:
                    await gpt.delete(cid)
        finally:
            for job in jobs:
                job.cancel()

    media = {"mp3": "audio/mpeg", "aac": "audio/aac", "opus": "audio/ogg"}[fmt]
    return StreamingResponse(stream(), media_type=media)


async def health(req: Request):
    return JSONResponse({"ok": True, "token_days_left": round(gpt.token_days_left(), 2)})


async def refresher():
    while True:
        try:
            await gpt.refresh()
        except Exception:
            log.exception("refresh")
        # wake up right after the token expires: that's when a new one is issued
        await asyncio.sleep(max(60, min(12 * 3600, gpt.token_days_left() * 86400 + 60)))


async def watchdog():
    # `uv run` keeps this script's environment in uv's cache; when the cache is cleaned under a
    # running service every request fails (curl: CA bundle missing). Exit so systemd restarts us
    # and uv rebuilds the environment.
    while os.path.isdir(sys.prefix):
        await asyncio.sleep(60)
    log.error("environment %s is gone (uv cache cleaned?), exiting to be restarted", sys.prefix)
    os._exit(1)


@contextlib.asynccontextmanager
async def lifespan(app):
    global gpt
    gpt = ChatGPT()
    tasks = [asyncio.create_task(refresher()), asyncio.create_task(watchdog())]
    yield
    for task in tasks:
        task.cancel()


app = Starlette(routes=[Route("/v1/audio/speech", speech, methods=["POST"]), Route("/health", health)],
                lifespan=lifespan)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8811")))
