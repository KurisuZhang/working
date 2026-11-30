import openpyxl
p = "模型准出标准V6.0.xlsx"
wb = openpyxl.load_workbook(p, data_only=True)
for name in ["4 向量模型", "5 生成模型", "6 准出判定汇总"]:
    ws = wb[name]
    print("="*90)
    print(f"[{ws.title}] dims={ws.dimensions} max_row={ws.max_row} max_col={ws.max_column}")
    start = 26 if name == "4 向量模型" else 1
    for row in ws.iter_rows(min_row=start, max_row=ws.max_row):
        vals = []
        for c in row:
            if c.value is not None:
                v = str(c.value).replace("\n", " / ")
                vals.append(f"{c.coordinate}={v[:200]}")
        if vals:
            print(" | ".join(vals))
