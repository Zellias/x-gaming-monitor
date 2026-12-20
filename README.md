# X Gaming Viral Monitor + Telegram Bot

ابزار خودکار پایش حوزه گیمینگ در **X.com** برای شکار پست‌ها و اکانت‌هایی که (حتی با فالوور کم بین ۵۰۰ تا ۵ هزار نفر) یهو ویوی بالا می‌گیرند و ارسال آنی گزارش به **تلگرام**.

## ویژگی‌ها
- **کوکی ۱۰۰٪ خودکار:** تمام پروفایل‌های Chrome / Brave / Arc / Edge / Firefox / Safari روی مک را خودکار می‌گردد و پروفایل لاگین‌شده در `x.com` را استخراج و در `cookies.json` ذخیره می‌کند.
- **سازگار با اسکیمای ۲۰۲۶ X.com:** رهگیری مستقیم GraphQL (`SearchTimeline` و `UserTweets`) با پشتیبانی کامل از `relationship_counts.followers` و `tweet_counts.tweets`.
- **الگوریتم تشخیص Breakout:** محاسبه نسبت ویو به فالوور (`VFR`)، سرعت رشد ساعتی (`views/hr`) و امتیاز وزن‌دهی‌شده الگوریتم Phoenix.
- **ضداسپم و ردیابی اکانت‌های پرکار:** ذخیره تاریخچه در `monitor.db` (SQLite) و شناسایی اکانت‌های کوچکی که مکرراً وایرال می‌شوند.

## راه‌اندازی سریع

### ۱. تنظیم ربات تلگرام
فایل `.env.example` را کپی کرده و به `.env` تغییر نام دهید و توکن ربات و چت‌آیدی خود را وارد کنید:
```bash
cp .env.example .env
```
سپس در `.env`:
```env
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
TELEGRAM_CHAT_ID=123456789
```
*(توکن را از `@BotFather` و چت‌آیدی را از `@userinfobot` بگیرید.)*

### ۲. دستورات اجرا

```bash
# تست استخراج خودکار کوکی‌ها از مرورگرهای سیستم
uv run python main.py --test-cookies

# تست اتصال به تلگرام
uv run python main.py --test-telegram

# اجرای یک دور تست سریع بدون ارسال به تلگرام (چاپ در ترمینال)
uv run python main.py --once --quick --dry-run

# اجرای یک دور اسکن کامل (همه کوئری‌ها + اکانت‌های تحت نظر)
uv run python main.py --once

# اجرای دائمی در پس‌زمینه (هر ۱۵ دقیقه یک بار)
uv run python main.py --daemon
```

> **نکته:** اگر هیچ مرورگری روی سیستم لاگین نبود، می‌توانید یک بار دستور `uv run python main.py --login` را اجرا کنید تا مرورگر باز شود، لاگین کنید و کوکی‌ها برای همیشه در `cookies.json` ذخیره شوند.
