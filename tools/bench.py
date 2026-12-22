"""Field-level accuracy benchmark on 17 photos x 3 iterations (51 samples).
Single-frame semantics (no session merge): name / expiry / batch / state.
Writes /root/smoke/bench_results.jsonl; prints per-photo summary.
"""
import json, sys, time
sys.path.insert(0, "/maixapp/modelbest/current/apps/map_omni_cam2")
sys.path.insert(0, "/root/smoke")
from map_demos.config import credentials
from map_demos.vision import describe_jpeg, OCR_MODEL, OCR_PROMPT
from pillcore import find_drug_name, extract_expiry, extract_batch, decide

STRUCT = ("请从药瓶标签照片中提取信息，只输出一个JSON对象，不要解释：字段 "
          "name(药品通用名), spec(规格), manufacturer(生产企业), approval(批准文号), "
          "batch(产品批号), production_date(生产日期), expiry(有效期至), dosage(用法用量要点)。"
          "看不清填\"看不清\"，不要猜测。")

# photo, expected drug, expected expiry (YYYY-MM or None), expected batch (None = not checked)
CASES = [
    ("drug_0.jpg",  "硝苯地平缓释片", None, None),
    ("drug_1.jpg",  "消渴丸", None, None),
    ("drug_2.jpg",  "硝苯地平缓释片", "2027-10", "22510201"),
    ("drug_3.jpg",  "盐酸二甲双胍肠溶片", None, None),
    ("drug_4.jpg",  "阿司匹林肠溶片", "2025-06", "23072411"),
    ("drug_5.jpg",  "盐酸二甲双胍肠溶片", "2027-10", "20241142"),
    ("drug_6.jpg",  "阿司匹林肠溶片", None, None),
    ("drug_7.jpg",  "消渴丸", None, None),
    ("drug_8.jpg",  "硝苯地平缓释片", None, None),
    ("drug_9.jpg",  "阿司匹林肠溶片", None, None),
    ("drug_10.jpg", "消渴丸", "2028-03", "F33070"),
    ("drug_11.jpg", "卡托普利片", "2027-10", "25102211"),
    ("drug_12.jpg", "卡托普利片", None, None),
    ("drug_13.jpg", "深海鱼油胶囊", "2028-07", None),
    ("drug_14.jpg", "深海鱼油胶囊", None, None),
    ("drug_15.jpg", "氨糖软骨素钙片", "2028-01", "GT9026N6002"),
    ("drug_16.jpg", "氨糖软骨素钙片", None, None),
]
BACKS = {"drug_2.jpg", "drug_4.jpg", "drug_5.jpg", "drug_10.jpg", "drug_11.jpg",
         "drug_13.jpg", "drug_15.jpg"}
ITER = 3

cred = credentials()
out = open("/root/smoke/bench_results.jsonl", "w", encoding="utf-8")
for it in range(ITER):
    for photo, exp_drug, exp_expiry, exp_batch in CASES:
        rec = {"iter": it, "photo": photo, "exp_drug": exp_drug,
               "exp_expiry": exp_expiry, "exp_batch": exp_batch}
        try:
            jpeg = open("/root/smoke/drugs/" + photo, "rb").read()
            ocr = describe_jpeg(cred.api_key, jpeg, OCR_PROMPT, signer=cred.signer, model=OCR_MODEL) or ""
            try:
                struct = describe_jpeg(cred.api_key, jpeg, STRUCT, signer=cred.signer) or ""
            except Exception as e:
                struct = ""
                rec["struct_fail"] = repr(e)[:80]
            full = ocr + "\n" + struct
            name, _ = find_drug_name(full)
            e = extract_expiry(full)
            expiry = f"{e[0]}-{e[1]:02d}" if e else None
            batch = extract_batch(full)
            d = decide(ocr, struct, expected_name=exp_drug)
            rec.update(got_drug=name, got_expiry=expiry, got_batch=batch,
                       state=d["state"],
                       name_ok=name == exp_drug,
                       expiry_ok=expiry == exp_expiry,
                       batch_ok=(True if exp_batch is None else batch == exp_batch),
                       state_ok=(d["state"] == ("NEED_BACK" if photo not in BACKS else
                                                {"drug_4.jpg": "EXPIRED_BLOCK",
                                                 "drug_13.jpg": "SUPPLEMENT_PASS",
                                                 "drug_15.jpg": "SUPPLEMENT_PASS"}.get(photo, "OK_PASS"))))
        except Exception as ex:
            rec["error"] = repr(ex)[:120]
        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        print("DONE", it, photo, rec.get("state"), rec.get("name_ok"), rec.get("expiry_ok"), flush=True)
        time.sleep(1)
out.close()
print("BENCH_ALL_DONE")
