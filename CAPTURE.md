# الكابتشر — دليل عملي

الهدف: تاخد **الجلسة الحقيقية** من تطبيق YoHo (لوجين → قايمة الغرف → دخول غرفة ~30 ثانية → خروج)
وتطلّع منها أربع حاجات:

1. الـ **host + port** الحقيقيين
2. الـ **opcodes** بتاعة كل أمر
3. أسماء **الحقول** الحقيقية على السلك
4. قيم **الكودات** (نجاح / فشل / غرفة مليانة...)

وبعدها تحطهم في `protocol_map.json` — من غير ما تعدّل أي كود.

الطقم كله stdlib Python، مفيش أي مكتبات خارجية.

```
tools/
├── capture_proxy.py     بروكسي محلي بيسجّل الترافيك (TCP عادي أو TLS)
├── capture_pcap.py      يحوّل ملف .pcap (tcpdump / PCAPdroid / Wireshark) لـ capture.jsonl
├── capture_analyze.py   يحلّل capture.jsonl ويطلّع التقرير + protocol_map مرشّح
├── frida_capture.js     هوك على سوكتات التطبيق + Cipher.doFinal (يتخطى الـ pinning)
└── capture_common.py    مشترك بين الأدوات
```

الشكل الموحّد للـ capture: ملف JSON Lines اسمه `capture.jsonl`، كل سطر record:

```json
{"ts":1767...,"conn":1,"dir":"c2s","kind":"frame","opcode":16,"seq":1,"flags":0,
 "len":23,"json":{"deviceId":"…","appVersion":"…"},"b64":"…"}
{"ts":1767...,"conn":1,"dir":"s2c","kind":"raw","len":512,"hex":"…","note":"framing mismatch: …"}
```

لو البايتات مش على الفريمينج الحالي (magic/version غلط، أو البروتوكول مشفّر/مضغوط)، الأداة
بتحوّل نفسها تلقائيًا لوضع **raw** وتسجّل الـ hex — فمش بتضيّع حاجة.

---

## الطريقة 1 — بروكسي محلي (`capture_proxy.py`)

مناسبة لما تقدر توجّه ترافيك الجهاز على البروكسي (جهاز فيه روت، أو محاكي، أو Termux).

### 1.1 شغّل البروكسي

```bash
python3 tools/capture_proxy.py \
    --listen 127.0.0.1:8888 \
    --target <REAL_HOST>:<REAL_PORT> \
    --out capture.jsonl
```

- لو السيرفر الحقيقي على TLS زوّد `--upstream-tls` (والاتصال بيقبل شهادة أي سيرفر افتراضيًا).
- لو العميل نفسه بيتكلم TLS معانا: `--listen 0.0.0.0:8888 --listen-tls --tls-cert cert.pem --tls-key key.pem`
  (وساعتها لازم الجهاز يثق بالـ CA بتاعك).
- إعدادات الفريمينج: `--magic 5948 --version 1` (أو `--no-decode` يسجّل raw خالص).

### 1.2 وجّه الجهاز على البروكسي

**جهاز أندرويد عليه روت (أوضح طريقة، ترافيك TCP خام):**

```bash
adb reverse tcp:8888 tcp:8888                      # منفذ الجهاز -> الكمبيوتر
adb shell su -c 'iptables -t nat -A OUTPUT -p tcp --dport <REAL_PORT> -j REDIRECT --to-ports 8888'
# ... اعمل الجلسة على التطبيق ...
adb shell su -c 'iptables -t nat -D OUTPUT -p tcp --dport <REAL_PORT> -j REDIRECT --to-ports 8888'
```

**محاكي:** نفس الكلام (أو `adb emu` / شبكة host-only + تعديل hosts لو اسم الدومين معروف).

**Termux على نفس الجهاز:** شغّل البروكسي جوه الجهاز وسمّع على `127.0.0.1:8888`،
والـ iptables يعمل REDIRECT على 8888 (من غير `adb reverse`).

البروكسي بيطبع سطر لكل فريم وهو شغّال:
`[12:04:11] conn1 c2s op=16 seq=1 len=23 {"deviceId":"…","appVersion":"…"}`

### 1.3 اقفل التسجيل وشوف النتيجة

`Ctrl+C` → عندك `capture.jsonl`. كمّل من خطوة **التحليل** تحت.

---

## الطريقة 2 — Frida (`frida_capture.js`)

مناسبة لما التطبيق فيه **certificate pinning** (فالبروكسي مش هيشوف جوه TLS)، أو لما البايدلود
مشفّر/مضغوط **قبل** ما يوصل للسوكِت.

السكربت بيهوك:

- `connect` — يعرف الـ fds اللي فعلاً سوكتات ومين الـ ip:port
- `send / recv / write / read / sendto / recvfrom` — كل بايت على السوكِت
- `javax.crypto.Cipher.doFinal` — **النص قبل التشفير وبعده** (ودي اللي تطلّع لك الـ JSON الحقيقي
  لو التطبيق بيعمل AES بنفسه)

```bash
# جهاز فيه frida-server شغال (روت)
frida -U -f <PACKAGE> -l tools/frida_capture.js
# ... كمّل الجلسة على التطبيق: لوجين → قايمة غرف → غرفة 30 ثانية → خروج ...
adb pull /data/local/tmp/yoho_capture.jsonl .
```

الملف اللي على الجهاز بيبقى فيه سطرين نوع:

```json
{"ts":..,"kind":"socket","fd":42,"dir":"c2s","b64":"…"}
{"ts":..,"kind":"cipher","alg":"AES/GCM/NoPadding","mode":"ENCRYPT","in_b64":"…","out_b64":"…"}
```

التحليل: `python3 tools/capture_analyze.py yoho_capture.jsonl --source frida`
(بيعيد تركيب الفريمات من سوكِت chunks لوحده).

> ملاحظة: لو مفيش روت، Frida محتاج نسخة aplikation معدّلة/قابلة للـ debug — ساعتها الأسهل الطريقة 1
> على جهاز تاني أو محاكي.

---

## الطريقة 3 — pcap (`capture_pcap.py`)

لو سجّلت على الجهاز نفسه:

```bash
# على الجهاز (روت): يعرف الـ IP من فحص الـ DNS أو من الـ APK
adb shell su -c 'tcpdump -i any -s 0 -w /sdcard/yoho.pcap host <SERVER_IP>'
adb pull /sdcard/yoho.pcap .

python3 tools/capture_pcap.py yoho.pcap -o capture.jsonl
```

أو PCAPdroid (بيصدّر pcap من غير روت). بيدعم pcap كلاسيكي (Ethernet / raw IP / Linux SLL / loopback).
لو الملف pcapng: `editcap -F pcap in.pcapng out.pcap`.

---

## التحليل

```bash
python3 tools/capture_analyze.py capture.jsonl \
    --timeline 80 \
    --report capture_report.md \
    --write-map protocol_map.capture.json
```

### اللي بيطلّعه التقرير

| قسم | المحتوى |
|---|---|
| CAPTURE SUMMARY | عدد الفريمات/الاتصالات/المدة + الفريمينج |
| OPCODES OBSERVED | جدول: opcode، hex، الاتجاه، التكرار، الطول min/avg/max، الحقول |
| PAYLOAD DETAIL | لكل opcode: كل حقل بنوعه وقيمه المتكررة + أمثلة جاهزة |
| FIELD MAPPING | كل اسم حقل على السلك → الاسم المنطقي (device_id، token، room_id...) |
| INTEGER CODE VALUES | كل حقل شكله كود ومنطقيًا أخذ إيه قيم (0، 401، 1003...) |
| INFERRED OPCODE ROLES | تخمين دور كل opcode مع مستوى ثقة + السبب |
| NON-JSON PAYLOADS | هل البايدلود مضغوط/مشفّر عشان ترجع للطريقة 2 |

`--write-map` بيكتب `protocol_map.capture.json` = الخريطة القديمة + كل حاجة اتعلّمت من الكابتشر،
مع كل الأدلة محفوظة تحت مفتاح `capture` (تقريّرهم بنفسك قبل الثقة).

### تطبيق النتيجة

```bash
cp protocol_map.capture.json protocol_map.json
```

بعدها شغّل البوت على السيرفر. لو حاجة غلط: رجّع النسخة القديمة، غيّر المفتاح في الـ JSON،
ومفيش كود بيتغير.

---

## كابتشر الصناديق / اللوجين بالباسورد

- **الصناديق**: اعمل الجلسة على التطبيق وافتح شاشة الصناديق وافتح صندوق واحد، وسجّل زي العادي.
  التقرير هيطلّع أوب كودز: قائمة الصناديق + فتح صندوق + أسماء الحقول (`boxId`/`count`/`rewards`...)
  وقيم الكودات (`box_empty`...). حطّهم في `protocol_map.json` تحت `box_list` / `box_open` / `fields` / `codes`.
- **اللوجين بالباسورد**: اعمل logout ودخول بالرقم+الباسورد جوه الكابتشر. لو التطبيق بيبعت حقل
  `account`/`password` (أو أسماء تانية) هتلاقيهم في قسم FIELD MAPPING — غيّر `fields.account` /
  `fields.password` في الـ map. لو فيه أوب كود مخصوص لباسورد لوجين، سمّيه `login_password` /
  `login_password_ack` في `opcodes` والبوت هيستخدمه تلقائيًا.

## أسئلة سريعة

**فهمت الـ opcodes بس الـ host/port لسه مش معروفين**
الـ host/port بيطلعوا من سطر `connect` (طريقة Frida) أو من الـ pcap (أول SYN).
من الـ APK: `apktool d app.apk` وادور على دومين/منفذ أو IP في `strings`/`res`/`assets`.

**الـ payload كله باين `raw` ومش بيتفكّ لفريمات**
الفريمينج مش مطابق → بص على `hex` في التقرير، جرّب `--magic`/`--version` تاني، أو شوف أول
بايتين: لو `1f8b` يبقى gzip، لو الطول مضاعف 16 وentropy عالي يبقى تشفير → الطريقة 2.

**التطبيق بيستخدم TLS وفي pinning**
الطريقة 2 (Frida) هي الأسرع، وبيهوك `Cipher.doFinal` لو فيه AES على مستوى التطبيق كمان.

**عايز أتأكد إن الكابتشر شغّال قبل ما أروح على الجهاز**
شغّل السيرفر الوهمي والبوت من الاتنين على البروكسي:

```bash
python3 tools/mock_server.py --port 9000 &
python3 tools/capture_proxy.py --listen 127.0.0.1:9999 --target 127.0.0.1:9000 --out test.jsonl
# عدّل config.json endpoint.port إلى 9999 ثم:
python3 -m yoho.main -c config.json --once
python3 tools/capture_analyze.py test.jsonl --timeline 20
```
