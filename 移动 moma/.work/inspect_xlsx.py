import openpyxl
p = "模型准出标准V6.0.xlsx"
wb = openpyxl.load_workbook(p, data_only=True)
print("SHEETS:", wb.sheetnames)
for ws in wb.worksheets:
    print("="*90)
    print(f"[{ws.title}] dims={ws.dimensions} max_row={ws.max_row} max_col={ws.max_column} state={ws.sheet_state}")
    print("merged:", [str(r) for r in ws.merged_cells.ranges][:20])
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 200)):
        vals = []
        for c in row:
            if c.value is not None:
                v = str(c.value).replace("\n", " / ")
                vals.append(f"{c.coordinate}={v[:160]}")
        if vals:
            print(" | ".join(vals))
