# فحص استمرارية محافظ Paper في Neon — قراءة فقط

توجد طريقتان مختلفتان لتخزين حالة Paper في المشروع؛ لذلك يجب عدم فحص المحافظ الثلاث بالطريقة نفسها.

## MAIN

تُخزَّن لقطة MAIN في جدول `paper_runtime_state`، ويرتبط سجل تاريخ الإغلاق بجدولي `paper_position_history` و`paper_position_history_meta`.

الفحص:

```bash
python scripts/neon_paper_state_preflight.py
```

ويستخدم المفتاح بالترتيب نفسه الذي يستخدمه Runtime:

1. `PAPER_RUNTIME_STATE_KEY`
2. `RENDER_SERVICE_ID`
3. `PAPER_VENUE_MODE`
4. `MAIN`

يمكن تمرير `--state-key` فقط عند معرفة مفتاح حقيقي موجود مسبقاً في جدول `paper_runtime_state`. هذا الخيار لا يحوّل فحص MAIN إلى فحص BYBIT أو OKX.

## BYBIT وOKX (ومختبر BINANCE المعزول)

حالات المختبرات المستقلة تُخزَّن كسجل واحد قابل للاستبدال داخل `paper_evidence`، باستخدام نوع دليل منفصل لكل منصة:

- `PAPER_LAB_STATE_BYBIT`
- `PAPER_LAB_STATE_OKX`
- `PAPER_LAB_STATE_BINANCE` (إن استُخدم المختبر المعزول)

الفحص الصحيح:

```bash
python scripts/neon_paper_lab_state_preflight.py --venue BYBIT
python scripts/neon_paper_lab_state_preflight.py --venue OKX
```

يمكن تشغيل BINANCE المعزول بالطريقة نفسها مع `--venue BINANCE`.

تتأكد الأداة من وجود لقطة واحدة فقط، وتطابق هوية السجل والمنصة وإصدار المخطط، وسلامة فك ضغط اللقطة، وصحة بنية الحساب والمراكز وهوياتها. يعرض التقرير أعداداً إجمالية فقط ولا يطبع الأرصدة أو تفاصيل المراكز.

## حدود السلامة

- يستخدم فحص المختبرات `PAPER_EVIDENCE_DATABASE_URL` صراحةً؛ ولا يعود تلقائياً إلى `DATABASE_URL`.
- يقرأ عبر `PostgresEvidenceStore.read_all_readonly()` فقط. لا يستدعي `read_all()` الذي قد يهيئ المخطط.
- غياب السجل نتيجة `BLOCKED`، وفشل قاعدة البيانات نتيجة `READ_ERROR`؛ لا تُفسر أي منهما كحساب جديد فارغ.
- لا تُنشأ جداول أو فهارس، ولا تُكتب أو تُحذف أو تُعدّل أي صفوف.
- فحص سجل BTC Recovery له أداة منفصلة: `scripts/neon_btc_recovery_event_preflight.py`.
- هذه الأدوات لا تثبت وحدها اكتمال كل سجل نتائج الصفقات `PAPER_OUTCOME`؛ فهذا يحتاج فحص استمرارية مستقل ومقارنة مع بيانات التقارير.
- لم يُشغّل أي من هذه الفحوص على Neon المستضافة ضمن هذا التغيير.

## حالة الدمج والتشغيل

التغييرات ضمن PR #314 بوصفها أدوات تشخيصية فقط. لا يتم دمج PR أو نشره أو ربط مراقب BTC Recovery بالتشغيل الإنتاجي من خلال هذه الأدوات.


## MAIN: اختبار PostgreSQL الفعلي والاستعادة

أُضيف اختبار تكامل مستقل لـMAIN:

- يحفظ لقطة MAIN باستخدام `PostgresPaperRuntimeStateStore` الحقيقي في مخطط PostgreSQL مؤقت.
- يحفظ سجل مركز مغلق حديث مع Manifest مكتمل وعدد مطابق.
- ينشئ مخزناً جديداً ويستعيد لقطة الحساب وأرشيف المراكز للتحقق من الاستمرارية بعد إعادة إنشاء الكائن.
- يشغّل `scripts/neon_paper_state_preflight.py` على اتصال PostgreSQL الحقيقي داخل معاملة READ ONLY.
- يحاول الاختبار تنفيذ `CREATE TABLE` بعد بدء معاملة القراءة فقط، ويتأكد أن PostgreSQL يرفضه، وأن الجدول لم يُنشأ.
- يختبر أيضاً عدم تطابق عدد السجلات مع Manifest؛ النتيجة يجب أن تكون `HISTORY_ARCHIVE_INCOMPLETE` مع بقاء القيمة التالفة كما هي دون إصلاح تلقائي.
- يتحقق من أن غياب الجداول ينتج `RUNTIME_SCHEMA_INCOMPLETE` دون إنشاء الجداول.

تُنفّذ هذه الاختبارات فقط على خدمة PostgreSQL 16 المؤقتة في GitHub Actions باستخدام `PAPER_BTC_RECOVERY_TEST_DATABASE_URL`. لا تستخدم اتصال Neon المستضاف ولا تغيّر مفاتيح MAIN أو BYBIT أو OKX.
