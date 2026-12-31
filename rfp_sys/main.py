"""Launcher kept so `uvicorn main:app` and `python main.py` work as before. The code is in rfp_sys/api/main.py."""
from rfp_sys.api.main import app  # noqa: F401

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("rfp_sys.api.main:app", host="127.0.0.1", port=8000, reload=False)
