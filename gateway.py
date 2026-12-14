import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
import uvicorn

BASE_DIR = Path(__file__).resolve().parent
STAGE1_DIR = BASE_DIR / "RFP-Evaluation"
STAGE2_DIR = BASE_DIR / "rfp_sys"

sys.path.insert(0, str(STAGE1_DIR))
sys.path.insert(0, str(STAGE2_DIR))

# Load Stage 1 (RFP-Evaluation)
os.chdir(STAGE1_DIR)
from app.main import app as stage1_app

# Load Stage 2 (rfp_sys). Same module the Stage 1 handoff imports, so there is one copy.
os.chdir(STAGE2_DIR)
from rfp_sys.api.main import app as stage2_app

os.chdir(BASE_DIR)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Mounted apps do not run their own lifespan: start Stage 1's (resumes unfinished jobs, shuts down cleanly).
    async with stage1_app.router.lifespan_context(stage1_app):
        yield

master_app = FastAPI(title="SCS Unified RFP Suite", lifespan=lifespan)

@master_app.get("/")
def root():
    return RedirectResponse(url="/stage1/")

master_app.mount("/stage1", stage1_app)
master_app.mount("/stage2", stage2_app)

if __name__ == "__main__":
    uvicorn.run(master_app, host="127.0.0.1", port=8000)