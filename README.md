# Telegram HTML Decoder Bot (Python)

এই বট HTML/HTM ফাইল Telegram-এ Document হিসেবে নেয়, সমর্থিত obfuscation layer-গুলো staticভাবে decode করে এবং ফলাফল `.html.txt` হিসেবে ফেরত দেয়। শনাক্ত করা inline script-গুলো আলাদা `.js.txt` ফাইল হিসেবেও দিতে পারে। আপলোড করা JavaScript কখনো execute করা হয় না; বাহ্যিক script/URL-ও fetch করা হয় না।

## চালানো

```bash
python3 -m pip install -r requirements-telegram-decoder.txt
python3 telegram_html_decoder_bot.py
```

`telegram_html_decoder_bot.py` ফাইলের শুরুতে `BOT_TOKEN = "PASTE_YOUR_BOTFATHER_TOKEN_HERE"` লাইনটি খুঁজে placeholder-এর বদলে BotFather থেকে পাওয়া token বসান। `/start` দিয়ে শুরু করে HTML ফাইল বা HTML ফাইল থাকা ZIP-টি **Document** হিসেবে পাঠান। ZIP-এর সর্বোচ্চ আপলোড 10 MB; এতে সর্বোচ্চ 20টি HTML/TXT ফাইল, প্রতি ফাইল সর্বোচ্চ 5 MB, মোট uncompressed ডেটা সর্বোচ্চ 20 MB গ্রহণ করা হয়। Nested path extraction করা হয় না; output ZIP-এ নামগুলো নিরাপদভাবে flat করা হয়। একাধিক আলাদা HTML চাইলে ফাইলগুলো একটির পর একটি পাঠান—প্রতিটির ফল আলাদা আসবে।

## Railway সম্পর্কে জরুরি তথ্য

Telegram Bot API-তে বটের token ছাড়া বট authenticate বা চালানো যায় না। এই সংস্করণে token সরাসরি Python ফাইলে বসে, তাই Railway-তেও চালানো যাবে যদি `BOT_TOKEN`-এ token দেওয়া থাকে। তবে token-সহ Python ফাইল GitHub-এ push বা অন্য কাউকে পাঠাবেন না; ভুল করে প্রকাশ হয়ে গেলে BotFather-এ token revoke করে নতুন token নিন।
