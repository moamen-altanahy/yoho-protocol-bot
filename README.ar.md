# YoHo Room Bot (Python — بروتوكول مباشر، من غير محاكي)

بوت بيشتغل على لينكس، بيفتح اتصال TCP/TLS مباشر مع سيرفر YoHo، يعمل scan للغرف، يدخل الغرفة
اللي تنطبق عليها شروطك، يقعد فيها مدة محددة، يخرج، ويعيد المحاولة — مع إعادة اتصال تلقائية
(exponential backoff + jitter) وهارت-بيت (ping/pong) ولوجز منظّمة. وفي نفس الجلسة بيفتح صناديق
الحساب ويسجّل الجوائز، وبيسجّل الدخول إما بتوكن أو برقم الحساب وكلمة السر — من غير ما تحتاج توكن أصلًا.

**مكوّنات المشروع**

```
yoho-bot/
├── config.example.json     إعدادات جاهزة (انسخها لـ config.json)
├── .env.example            نفس الإعدادات كمتغيرات بيئة
├── protocol_map.json       خريطة الأوب كودز/أسماء الحقول (بتتعدّل من غير كود)
├── tools/mock_server.py    سيرفر وهمي بنفس الفريمينج للتجربة المحلية
└── yoho/
    ├── main.py             الـ CLI
    ├── bot.py              المشرف: اتصال → هاكشيك → لوجين → لوبات → ريكانكت
    ├── adapter.py          ProtocolMap + DirectAdapter (أوب كودز، pending requests، events)
    ├── transport.py        FrameConnection (TCP/TLS + قراءة الفريمات)
    ├── frames.py           الفريمينج: header 14 بايت + payload JSON + codec
    ├── rooms.py            Room / RoomFilter / RoomScanner / RoomRunner
    ├── boxes.py            Box / BoxFilter / BoxScanner / BoxRunner وتحليل الجوائز
    ├── state.py            الكولداون وتاريخ الدخول وتاريخ الصناديق (state.json)
    ├── config.py           تحميل الإعدادات + قراءة متغيرات البيئة
    ├── logging_setup.py    لوجز نصية أو JSON
    └── errors.py
```

## 1) المتطلبات

- Python 3.10 أو أحدث (مفيش أي مكتبات خارجية — stdlib بس)
- اتصال شبكي مباشر بالـ endpoint بتاع YoHo (host + port)

```bash
cd yoho-bot
cp config.example.json config.json
cp protocol_map.json protocol_map.json   # موجود بالفعل
```

## 2) الـ protocol_map (أهم خطوة)

البروتوكول الحقيقي لـ YoHo مِلك الشركة ومتغيّر، فالتكامل كله **data-driven**: كل الأوب كودز
وأسماء الحقول وقيم الكودات موجودة في `protocol_map.json`. يعني بعد ما تجيب القيم الحقيقية
من عندك، بتعدّل الـ JSON وخلاص — مش هتلمس أي كود.

المفاتيح المطلوبة:

| مفتاح | معناه |
|---|---|
| `framing.magic` / `framing.version` | أول 2 بايت + رقم النسخة في الهيدر |
| `opcodes.*` | أوب كود كل عملية (`hello`, `login`, `room_list`, `room_join`, `ping`...) |
| `fields.*` | اسم الحقل على السلك (`deviceId`, `token`, `roomId`, `rooms`...) |
| `codes.*` | قيم النتيجة (`ok`, `unauthorized`, `room_full`...) |

طرق الحصول على القيم (اختَر اللي يناسبك):

1. **من جهاز أندرويد مملوك لك + Captures**: تشغّل `mitmproxy` على الكمبيوتر وتوجّه الجهاز عليه،
   مع Frida لتخطّي الـ certificate pinning إن وُجد، وتشوف الفريمات/الأوب كودز.
2. **تحليل APK**: `apktool d app.apk` أو jadx، وتدور على أسماء الحقول (`deviceId`, `roomId`...)
   ودوال بناء الحزمة (packet builder) لاستخراج ترتيب الحقول والأوب كودز.
3. **من الـ endpoint**: تعرف الـ host/port اللي التطبيق بيستخدمه (من الـ APK أو الـ DNS).

بعد كده حطّ host + port + device_id + token في `config.json`:

```json
{
  "endpoint": { "host": "HOST", "port": 12345, "tls": true, "tls_verify": false },
  "auth": { "device_id": "…", "token": "…", "app_version": "…", "channel": "" }
}
```

## 2.5) نسخة التطبيق (app_version)

البوت بيبعت `app_version` في الـ handshake والـ login، والقيمة الافتراضية في `config.example.json`
هي **`PUT-YOUR-APP-VERSION`** — حطّ مكانها نسخة التطبيق اللي العميل بيستخدمها. لو حبيت تغيّرها من غير
ما تعدّل الملف:

```bash
python3 -m yoho.main -c config.json --app-version PUT-YOUR-APP-VERSION
```

أو من `config.json` → `auth.app_version`.

للحصول على رقم النسخة بالظبط من الجهاز Rooted:

```bash
adb shell dumpsys package <package_name> | grep versionName
# أو من الـ APK نفسه:
aapt dump badging app.apk | grep versionName
```

⚠️ لو النسخة مختلفة عن نسخة العميل اللي بتتوقعها السيرفر، الـ login ممكن يترفض أو قائمة الغرف ترجع فاضية.

## 2.7) الصندوق — لوحة أوامر تفاعلية

بدل ما تشغّل البوت بالكوماند لاين، فيه لوحة تفاعلية (صندوق) بالمنيو:

```bash
python3 -m yoho.main --ui -c config.json
# أو
python3 -m yoho.ui -c config.json
```

اللوحة بتعرض: الإصدار، نسخة التطبيق، السيرفر، حالة البوت (شغّال/متوقف) ومدة التشغيل، آخر حدث،
مدة القعدة وسكان كل كام ثانية. والأوامر:

| الرقم | الأمر |
|---|---|
| 1 | تشغيل البوت |
| 2 | إيقاف البوت |
| 3 | سكان الغرف مرة واحدة (وعرض قائمة الغرف) |
| 4 | تحديث الحالة |
| 5 | آخر 20 سطر من اللوج |
| 6 | تعديل إعدادات سريعة (app_version / dwell / interval / join_attempts / host / port / account / password / الصناديق) |
| 7 | فتح الصناديق مرة واحدة |
| 0 | خروج |

التعديل من (6) بيتكتب على طول في `config.json` وبيتطبّق في نفس اللحظة. واللوحة بتعرض كمان وضع
اللوجين (باسورد أو توكن) وحالة لوب الصناديق.

## 2.8) اللوجين برقم + باسورد (من غير توكن)

`auth.mode` بيحدد طريقة الدخول:

| الوضع | اللي بيتبعت | إمتى تستخدمه |
|---|---|---|
| `password` | `account` + `password` | الحالة العادية: حساب العميل نفسه، من غير كابتشر توكن |
| `token` | توكن موجود عندك | توكن اتجاب من كابتشر أو العميل سلّمه |
| `auto` | التوكن لو موجود، وإلا الحساب والباسورد | عايز التوكن يتستخدم أول ما يكون موجود |

أي توكن بيرجعه السيرفر بعد لوجين الباسورد بيتسجّل للجلسة، وبيتكتب في `config.json` لو
`auth.cache_token` مفتوح، فإعادة الاتصال تقدر تستخدمه. والتوكن المرفوض بيرجع تلقائيًا مرة واحدة
لرقم الحساب والباسورد — وده اللي بيخلي `auto` آمن. و`device_id` بيتولّد لوحده لو سيبته فاضي.

```bash
python3 -m yoho.main -c config.json --auth-mode password --account ACCOUNT --password PASSWORD
```

الباسورد على الكوماند لاين بيظهر في `ps` وفي تاريخ الشل. على السيرفر حطّه في `.env` أو في بيئة
الخدمة — أسماء المتغيرات تحت في 2.10.

## 2.9) الصناديق (boxes / chests)

مع `boxes.enabled` البوت بيشغّل لوب تاني جنب لوب الغرف: يجيب قايمة صناديق الحساب، يفلترها، يفتحها،
يقرأ الجوائز من الرد، يسجّل الإجماليات في `state.json`، ويستنى `boxes.interval_seconds` قبل الدورة
اللي بعدها. اللوب منفصل عشان صندوق مرفوض ما يوقفش لوب الغرف، وصندوق فشل ما يوقفش اللي بعده.

النداءين data-driven زي الباقي: `opcodes.box_list` و`opcodes.box_open`، ومعاهم `fields.box_id`
و`fields.boxes` و`fields.rewards` وغيرهم في `protocol_map.json`. وقارئ الجوائز بيقبل الأشكال
المعتادة (قايمة تحت `rewards` أو `items` أو `drops` أو `awards` أو `prize`، أو أوبجكت واحد، أو نفس
الكلام جوّه `data`)، فمفتاح غير متوقع مش معناه نتيجة فاضية.

| المفتاح | الوظيفة |
|---|---|
| `boxes.enabled` | يشغّل لوب الصناديق مع الجلسة |
| `boxes.interval_seconds` | كل قد إيه يبص على الصناديق |
| `boxes.pages` / `page_size` | كم صفحة يسحب من القايمة |
| `boxes.max_per_cycle` | أقصى عدد صناديق يفتحها في الدورة |
| `boxes.open_count` | كام صندوق من نفس النوع في الطلب الواحد |
| `boxes.only_types` / `skip_types` | يبقي أو يستبعد بالاسم أو النوع |
| `boxes.min_count` | يتخطى الصندوق لو الكمية أقل من كده |
| `boxes.open_attempts` / `retry_delay_seconds` | إعادة المحاولة لما الطلب يتأخر |
| `boxes.cooldown_seconds` | يستبعد الصندوق المرفوض أو الفاشل للمدة دي |

الصندوق المرفوض (`box_empty` / `box_locked` / `insufficient`) بيتحط في كولداون على طول ومش بيتعاد،
والتايم أوت بيتعاد لحد `open_attempts`. الاتنين بيتسجلوا بالكود اللي السيرفر رجّعه.

## 2.10) الإعدادات من متغيرات البيئة (.env)

كل اللي فوق يقدر ييجي من البيئة بدل الملف، وده اللي بيتعمل على السيرفر: الباسورد يقعد في بيئة
الخدمة أو في ملف `.env`، مش في ملف جوّه الريبو.

```bash
cp .env.example .env      # واملا قيم العميل
python3 -m yoho.main      # مش محتاج -c لو البيئة فيها الـ endpoint
```

الترتيب: الافتراضيات في `yoho/config.py`، وبعدها `config.json` لو موجود، وبعدها `.env`، وبعدها
البيئة الحقيقية. المتغير في الشل بيكسب اللي في `.env`، والقيمة الفاضية بتتجاهل مش بتمسح إعداد.
`YOHO_CONFIG` بيحدد مسار ملف الإعدادات، و`YOHO_ENV_FILE` بيوجّه لـ `.env` في مكان تاني،
و`YOHO_HOST` هو اللي بيخلي الملف اختياري. القايمة الكاملة في `.env.example`، والمهم منها:
`YOHO_HOST`, `YOHO_PORT`, `YOHO_AUTH_MODE`, `YOHO_ACCOUNT`, `YOHO_PASSWORD`, `YOHO_APP_VERSION`,
`YOHO_BOXES_ENABLED`. وأي قيمة غلط بتوقف البوت عند البداية باسم المتغير، مش بتشتغل بنص إعداد.

## 2.11) الكابتشر (capture) — تعبئة `protocol_map.json` من الترافيك الحقيقي

فيه طقم كابتشر كامل تحت `tools/` ودليل خطوة بخطوة في **`CAPTURE.md`**:

```
tools/capture_proxy.py     بروكسي محلي يسجّل الجلسة في capture.jsonl (TCP/TLS)
tools/capture_pcap.py      يحوّل ملف .pcap (tcpdump/PCAPdroid) إلى capture.jsonl
tools/frida_capture.js     Frida: يسجّل سوكتات التطبيق + Cipher.doFinal (يتخطى pinning)
tools/capture_analyze.py   تقرير كامل + protocol_map مرشّح (opcodes/fields/codes)
```

الجلسة المطلوبة: **لوجين → قايمة الغرف → دخول غرفة ~30 ثانية → خروج**.

```bash
# 1) سجّل
python3 tools/capture_proxy.py --listen 127.0.0.1:8888 \
    --target <HOST>:<PORT> --out capture.jsonl
# (أو frida / pcap حسب CAPTURE.md)

# 2) حلّل
python3 tools/capture_analyze.py capture.jsonl \
    --timeline 80 --report capture_report.md \
    --write-map protocol_map.capture.json

# 3) راجع وطبّق
cp protocol_map.capture.json protocol_map.json
```

التقرير بيطلّع: جدول كل opcode بالاتجاه والحقول، أسماء الحقول الحقيقية، قيم الكودات،
وتخمين دور كل opcode (hello/login/room_list/room_join...) بمستوى ثقة — ولو البايدلود مش
JSON بيقول لك مضغوط ولا مشفّر عشان تستخدم Frida.

## 3) التجربة محليًا (من غير معرفة حقيقية)

فيه سيرفر وهمي بيقول نفس الفريمينج + JSON، فتشوف البوت شغال فعليًا:

```bash
# terminal 1 — السيرفر الوهمي (بيقطع الاتصال كل 30 فريم عشان تتأكد من الريكانكت)
python3 tools/mock_server.py --port 9000 --drop-every 30

# terminal 2
python3 -m yoho.main -c config.json
```

هتلاقي في اللوج: `connecting` → `handshake ok` → `login ok` → `rooms scanned` → `joined room`
→ `staying in room` → `left room`، ولما الاتصال يقع `session failed, reconnecting` وبعدها
`connecting` تاني بأثناء الـ backoff.

Scan لمرة واحدة من غير ما يفضل شغال:

```bash
python3 -m yoho.main -c config.json --once
```

والسيرفر الوهمي بيقبل لوجين برقم وباسورد (أي حساب وكلمة سر غير فاضيين، و`password = "wrong"` بيرجع
401) وفيه 3 صناديق، واحد منهم فاضي عشان تجرّب كود `box_empty`:

```bash
python3 -m yoho.main -c config.json --open-boxes
# لازم تشوف: boxes scanned → box opened → rewards
```

## 4) التشغيل على السيرفر

```bash
nohup python3 -m yoho.main -c config.json > bot.out 2>&1 &
# أو: systemd unit
```

```ini
[Unit]
Description=YoHo room bot
After=network-online.target

[Service]
WorkingDirectory=/opt/yoho-bot
ExecStart=/usr/bin/python3 -m yoho.main -c /opt/yoho-bot/config.json
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

## 5) إعدادات مهمة في `config.json`

| المفتاح | الافتراضي | الوظيفة |
|---|---|---|
| `scan.interval_seconds` | 60 | كل قد إيه يعمل scan للغرف |
| `scan.pages` / `scan.page_size` | 3 / 50 | كم صفحة يسحب من قائمة الغرف |
| `scan.min_users` / `max_users` | 5 / 5000 | فلتر عدد المستخدمين |
| `scan.keywords` / `exclude_keywords` | [] | كلمات إجباري/ممنوعة في الاسم أو التاجز |
| `scan.language` | "" | فلتر لغة (مثلاً `ar`) |
| `scan.skip_locked` | true | يتخطى الغرف المقفولة |
| `scan.max_candidates` | 10 | أقصى عدد غرف يجرّبها في الدورة |
| `join.join_attempts` | 3 | عدد محاولات الدخول للغرفة |
| `join.dwell_seconds` | 120 | مدة البقاء في الغرفة |
| `join.leave_before_next` | true | يخرج قبل ما يدور على اللي بعدها |
| `join.rotate_rooms` | true | يستبعد الغرفة بعد الخروج عشان يدخل غرفة تانية |
| `join.room_cooldown_seconds` | 600 | مدة استبعاد الغرفة بعد فشل/خروج |
| `heartbeat.interval_seconds` | 20 | كل قد إيه يبعت ping |
| `heartbeat.max_missed` | 3 | بعد كام ping فاشل يعتبر الاتصال مقطوع وي reconnect |
| `reconnect.base_delay` / `max_delay` / `factor` / `jitter` | 1 / 60 / 2 / 0.3 | الـ backoff |
| `reconnect.max_attempts` | 0 | 0 = يعيد المحاولة للأبد |
| `auth.mode` | token | `password` أو `token` أو `auto` |
| `auth.account` / `auth.password` | فاضي | بيتستخدموا في `password` و`auto` |
| `auth.cache_token` | true | يحفظ التوكن اللي بيرجع من لوجين الباسورد |
| `boxes.enabled` | true | يفتح صناديق الحساب مع الغرف |
| `boxes.interval_seconds` / `max_per_cycle` / `open_count` | 300 / 10 / 1 | إيقاع لوب الصناديق وكميته |
| `log.level` | INFO | DEBUG لو عايز تشوف كل حاجة |
| `log.json` | false | true = لوجز JSON Lines |

## 6) سلوك الريكانكت بالتفصيل

- أي استثناء في الجلسة (قطع اتصال، تايم أوت، رفض لوجين) → يخرج من الجلسة، يقفل السوكت،
  يستنى `backoff_delay(attempt)` (base×factor^attempt مقيّد بـ max_delay ± jitter)،
  ثم يرجع يفتح اتصال من الأول: handshake → login → الـ لوبات.
- العدّاد يرجع صفر بعد أي جلسة ناجحة.
- الهارت-بيت: كل `interval_seconds` يبعت ping ويستنى pong بمهلة `timeout_seconds`؛
  بعد `max_missed` فشل متتالي يرفع `ConnectionClosed` فيدخل في الـ backoff.
- الإيقاف النظيف: `Ctrl+C` أو `SIGTERM` → يقفل الاتصال ويخرج بترتيب.

## 7) ملاحظات

- البوت مش محتاج محاكي ولا ADB — شغّال سوكِت عادي.
- لو البروتوكول الحقيقي مضغوط أو مشفّر (AES/gzip) بعد الفريمينج، عدّل `frames.py`
  (`encode_json` / `decode_json`) أو حط طبقة فك تشفير بين `FrameConnection` و`DirectAdapter`.
- الـ endpoint لازم يكون قابل للوصول من السيرفر بتاعك (بعض الشبكات بتحجب المنافذ).
- مفيش أي بيانات من التسليم الأصلي في الريبو: لا توكن ولا رقم ولا device id ولا جلسة ولا room id.
  الإعدادات بتتقرأ من `config.json` أو من البيئة، والاتنين متجاهلين في git، والملفات النموذجية فيها
  أماكن فاضية بس.
