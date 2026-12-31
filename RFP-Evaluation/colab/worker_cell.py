# ==== RFP model worker: Ollama on the Colab GPU, behind an API-key gate, with a public Cloudflare link ====
# Stop this cell to stop the worker. Settings (MODEL, SHARED_DIR, RFP_DIR, NEW_KEY, ...) are in the cell above,
# and the gate's code (/content/auth_proxy.py) is written by the cell before this one.
import json, os, re, secrets, shutil, subprocess, sys, time, urllib.error, urllib.request
from google.colab import drive

GATE_PORT = 8080
drive.mount("/content/drive")
CACHE = f"{SHARED_DIR}/ollama_models"   # on Drive, shared with the Resume Analyzer worker: downloaded once
LOCAL = "/content/ollama_models"        # on the Colab disk: fast to load
os.makedirs(CACHE, exist_ok=True)
os.makedirs(RFP_DIR, exist_ok=True)
os.makedirs("/content/logs", exist_ok=True)

if subprocess.run("nvidia-smi", shell=True, capture_output=True).returncode != 0:
    raise SystemExit("No GPU: Runtime > Change runtime type > T4 GPU, then run again.")
if not os.path.exists("/content/auth_proxy.py"):
    raise SystemExit("The API-key gate is missing: use Runtime > Run all (the cell above writes it).")

# The key lives on Drive so it stays the same between sessions; only the link changes.
KEY_FILE = f"{RFP_DIR}/api_key.txt"
key_is_new = NEW_KEY or not os.path.exists(KEY_FILE)
if key_is_new:
    with open(KEY_FILE, "w") as f:
        f.write(secrets.token_urlsafe(32))
API_KEY = open(KEY_FILE).read().strip()

print(">> Installing Ollama")
if not shutil.which("ollama"):
    subprocess.run("which zstd >/dev/null || (apt-get -qq update && apt-get -qq install -y zstd) >/dev/null; "
                   "curl -fsSL https://ollama.com/install.sh | sh > /content/logs/ollama-install.log 2>&1",
                   shell=True, check=True)

print(">> Copying the cached model from Drive")
shutil.copytree(CACHE, LOCAL, dirs_exist_ok=True)

print(">> Starting Ollama (reachable only from inside this Colab machine)")
subprocess.run("pkill -f 'ollama serve'; pkill -f cloudflared; pkill -f auth_proxy.py", shell=True)
env = {**os.environ, "OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_MODELS": LOCAL, "OLLAMA_KEEP_ALIVE": "-1",
       "OLLAMA_CONTEXT_LENGTH": str(CONTEXT_LENGTH), "OLLAMA_NUM_PARALLEL": str(PARALLEL),
       "OLLAMA_FLASH_ATTENTION": "1", "OLLAMA_KV_CACHE_TYPE": "q8_0"}
subprocess.Popen(["ollama", "serve"], env=env, stdout=open("/content/logs/ollama.log", "w"), stderr=subprocess.STDOUT)
time.sleep(5)

if MODEL not in subprocess.run(["ollama", "list"], env=env, capture_output=True, text=True).stdout:
    print(f">> Downloading {MODEL} (first time only) and saving it to Drive")
    subprocess.run(["ollama", "pull", MODEL], env=env, check=True, stdout=subprocess.DEVNULL)
    shutil.copytree(LOCAL, CACHE, dirs_exist_ok=True)

print(">> Loading the model onto the GPU")
subprocess.run(["ollama", "run", MODEL, "Reply with OK"], env=env, check=True, capture_output=True)
print(subprocess.run(["ollama", "ps"], env=env, capture_output=True, text=True).stdout)

print(">> Starting the API-key gate")
subprocess.Popen([sys.executable, "/content/auth_proxy.py"],
                 env={**os.environ, "RFP_API_KEY": API_KEY, "PROXY_PORT": str(GATE_PORT),
                      "OLLAMA_UPSTREAM": "127.0.0.1:11434"},
                 stdout=open("/content/logs/auth_proxy.log", "w"), stderr=subprocess.STDOUT)
time.sleep(2)


def call(url, key=None):
    """Returns the HTTP status of GET url (with the key if given) and the body."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""


gate = f"http://127.0.0.1:{GATE_PORT}"
no_key, _ = call(f"{gate}/v1/models")
wrong_key, _ = call(f"{gate}/v1/models", "wrong-key")
with_key, models = call(f"{gate}/v1/models", API_KEY)
if (no_key, wrong_key, with_key) != (401, 401, 200) or MODEL not in models:
    raise SystemExit(f"API-key gate self-test failed (no key: {no_key}, wrong key: {wrong_key}, "
                     f"right key: {with_key}); see /content/logs/auth_proxy.log")
print("   self-test passed: requests without the right key are refused")

print(">> Opening the Cloudflare link")
CLOUDFLARED = f"{SHARED_DIR}/cloudflared"
if not os.path.exists(CLOUDFLARED):
    urllib.request.urlretrieve("https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64", CLOUDFLARED)
shutil.copy(CLOUDFLARED, "/content/cloudflared")
os.chmod("/content/cloudflared", 0o755)
# The link points at the gate, never directly at Ollama
subprocess.Popen(["/content/cloudflared", "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{GATE_PORT}"],
                 stdout=open("/content/logs/cloudflared.log", "w"), stderr=subprocess.STDOUT)
url = None
for _ in range(60):
    m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", open("/content/logs/cloudflared.log").read())
    if m:
        url = m.group(0)
        break
    time.sleep(1)
if not url:
    raise SystemExit("No Cloudflare link: see /content/logs/cloudflared.log")

# A new link can take a few seconds to start answering
reachable = False
for _ in range(30):
    status, _ = call(f"{url}/health")
    if status == 200:
        reachable = True
        break
    time.sleep(2)

print("\n" + "=" * 72)
print("  RFP WORKER READY. Put these lines in the RFP pipeline's .env:")
print(f"    LLM_BASE_URL={url}/v1")
if key_is_new:
    print(f"    LLM_API_KEY={API_KEY}")
    print("  (new key: it is saved on your Drive and stays the same in later sessions)")
else:
    print("    LLM_API_KEY  unchanged from last time")
    print(f"  (saved on your Drive: {KEY_FILE.replace('/content/drive/', '')})")
print(f"    LLM_MODEL={MODEL}")
if not reachable:
    print("  WARNING: the link did not answer yet; give it a minute before starting a job.")
print("=" * 72)
print("Keep this tab open. Stop this cell (or close the session) to stop the worker.\n")


def running(pattern):
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0


while True:
    down = [name for name, pattern in (("Ollama", "ollama serve"), ("API-key gate", "auth_proxy.py"),
                                       ("Cloudflare link", "cloudflared tunnel")) if not running(pattern)]
    state = "worker running" if not down else f"STOPPED: {', '.join(down)}. Run this cell again"
    print(time.strftime("%H:%M"), state, url, flush=True)
    time.sleep(600)
