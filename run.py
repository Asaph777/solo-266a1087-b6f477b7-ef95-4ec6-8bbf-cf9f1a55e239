"""本地开发入口：python -m app 或 python run.py。"""

from app.web import app

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
