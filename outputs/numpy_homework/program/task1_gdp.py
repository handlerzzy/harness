"""任务一：各地区 GDP 分析。NumPy 负责计算，openpyxl 负责 Excel 读写。"""

from pathlib import Path
import numpy as np
from openpyxl import load_workbook, Workbook
import matplotlib.pyplot as plt



ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "2005-2025年分省GDP_官方修订口径.xlsx"
OUTPUT = ROOT / "others"
OUTPUT.mkdir(exist_ok=True)


def read_data():
    
    book = load_workbook(DATA_FILE, data_only=True)
    sheet = book["分省GDP_2005-2025"]
    years = np.arange(2015, 2022)
    columns = []
    
    for year in years:
        for column in range(2, sheet.max_column + 1):
            if str(sheet.cell(1, column).value) == str(year):
                columns.append(column)
                break
    if len(columns) != len(years):
        raise ValueError("数据表缺少 2015—2021 年中的某个年份。")

    names = []
    numbers = []
    for row in range(2, sheet.max_row + 1):
        name = sheet.cell(row, 1).value
        
        if name is None or "合计" in str(name) or str(name) == "全国":
            continue
        one_row = []
        for column in columns:
            value = sheet.cell(row, column).value
            if not isinstance(value, (int, float)):
                raise ValueError(str(name) + " 的 GDP 数据不完整。")
            one_row.append(value)
        names.append(name)
        numbers.append(one_row)
    book.close()

    names = np.array(names)                 
    gdp = np.array(numbers, dtype=float)    
    ids = np.arange(1, len(names) + 1)      
    if not np.all(np.isfinite(gdp)) or np.any(gdp <= 0):
        raise ValueError("本题 GDP 数据应当是有限的正数。")
    return ids, names, years, gdp


def write_table(sheet, header, rows, first_number_column, number_format):
    
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    for row in sheet.iter_rows(min_row=2, min_col=first_number_column):
        for cell in row:
            cell.number_format = number_format
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = 16
    sheet.freeze_panes = "B2"


def rank_one_year(names, years, gdp, year, display=True):
    column = year - int(years[0])
    values = gdp[:, column]                 
    order = np.argsort(-values)            
    rows = []
    for rank in range(len(names)):
        i = order[rank]
        rows.append([rank + 1, str(names[i]), float(values[i])])

    minimum = np.argmin(values)
    maximum = np.argmax(values)
    summary = [
        ["全国当年GDP汇总值", "31省合计", float(np.sum(values))],
        ["GDP最低地区", str(names[minimum]), float(values[minimum])],
        ["GDP最高地区", str(names[maximum]), float(values[maximum])],
        ["全国各地GDP平均值", "31省平均", float(np.mean(values))],
    ]
    if display:
        print("\n" + str(year) + " 年各地区 GDP 排名（亿元）")
        print("名次 - 地区 - GDP")
        for row in rows:
            print(f"{row[0]:2d} - {row[1]} - {row[2]:.2f}")
        for row in summary:
            print(f"{row[0]}：{row[1]}，{row[2]:.2f} 亿元")
    return rows, summary


def save_results(ids, names, years, gdp):
    
    book = Workbook()
    sheet = book.active
    sheet.title = "GDP数据"
    rows = []
    for i in range(len(names)):
        rows.append([int(ids[i]), str(names[i])] + gdp[i].tolist())
    write_table(sheet, ["序号ID", "地区"] + years.tolist(), rows, 3, "0.00")
    book.save(OUTPUT / "2015-2021各地区GDP数据.xlsx")

    
    book = Workbook()
    for j in range(len(years)):
        if j == 0:
            sheet = book.active
            sheet.title = str(years[j])
        else:
            sheet = book.create_sheet(str(years[j]))
        rows, summary = rank_one_year(names, years, gdp, int(years[j]), False)
        write_table(sheet, ["名次", "地区", "GDP（亿元）"], rows, 3, "0.00")
        sheet.append([])
        for row in summary:
            sheet.append(row)
            sheet.cell(sheet.max_row, 3).number_format = "0.00"
        sheet.column_dimensions["A"].width = 26
    book.save(OUTPUT / "2015-2021各地区GDP排名.xlsx")

    
    growth = (gdp[:, 1:] - gdp[:, :-1]) / gdp[:, :-1]
    growth = np.round(growth, 3)
    print("\n各地区 GDP 增长率（小数形式，保留三位小数）")
    print("地区\t" + "\t".join(str(year) for year in years[1:]))
    rows = []
    for i in range(len(names)):
        print(str(names[i]) + "\t" + "\t".join(f"{v:.3f}" for v in growth[i]))
        rows.append([str(names[i])] + growth[i].tolist())
    book = Workbook()
    sheet = book.active
    sheet.title = "GDP增长率"
    write_table(sheet, ["地区"] + years[1:].tolist(), rows, 2, "0.000")
    book.save(OUTPUT / "2016-2021各地区GDP增长率.xlsx")

    
    gdp_t = gdp.T
    book = Workbook()
    sheet = book.active
    sheet.title = "GDP转置"
    rows = []
    for i in range(len(years)):
        rows.append([int(years[i])] + gdp_t[i].tolist())
    write_table(sheet, ["年份"] + names.tolist(), rows, 2, "0.00")
    book.save(OUTPUT / "各地区GDP数据转置结果表.xlsx")
    return growth, gdp_t


def draw_gdp(names, years, gdp_t, year, show=True):
   
    values = gdp_t[year - int(years[0]), :]
    plt.rcParams["font.sans-serif"] = ["SimHei", "Microsoft YaHei", "Noto Sans CJK JP", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    plt.figure(figsize=(14, 6))
    
    plt.bar(names, values, color="steelblue")
    plt.title(str(year) + "年各地区GDP")
    plt.xlabel("地区")
    plt.ylabel("GDP（亿元）")
    plt.xticks(rotation=60, ha="right")
    plt.tight_layout()
    path = OUTPUT / (str(year) + "年各地区GDP柱状图.png")
    plt.savefig(path, dpi=150)
    if show:
        plt.show()
    plt.close()
    return path


def read_year():
    while True:
        try:
            year = int(input("请输入年份（2015—2021）："))
            if 2015 <= year <= 2021:
                return year
        except ValueError:
            pass
        print("请输入 2015 到 2021 之间的整数。")


def main():
    ids, names, years, gdp = read_data()
    print("地区数：", len(names), "GDP 数组形状：", gdp.shape)
    growth, gdp_t = save_results(ids, names, years, gdp)
    print("\n四个 Excel 结果已保存到：", OUTPUT)
    while True:
        print("\n1. 按年份查看 GDP 排名和汇总")
        print("2. 按年份绘制 GDP 柱状图")
        print("0. 退出")
        choice = input("请选择：").strip()
        if choice == "0":
            break
        elif choice == "1":
            rank_one_year(names, years, gdp, read_year())
        elif choice == "2":
            path = draw_gdp(names, years, gdp_t, read_year())
            print("图片已保存到：", path)
        else:
            print("请输入 0、1 或 2。")


if __name__ == "__main__":
    main()
