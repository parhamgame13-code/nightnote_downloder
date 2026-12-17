import sys
from pathlib import Path

# ریشه‌ی پروژه رو به sys.path اضافه می‌کنیم تا import هایی مثل
# `from utils.link_detector import ...` بدون نصب پکیج هم کار کنن.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# تست‌ها هیچ‌وقت Local Bot API Server واقعی دانلود/اجرا نکنن (build_bot_session)
import os  # noqa: E402

os.environ.setdefault("NN_BOT_API_ENSURED", "1")
# bot.config.Settings بدون BOT_TOKEN ساخته نمی‌شه؛ ترتیب جمع‌آوری تست‌ها نباید مهم باشه
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")
