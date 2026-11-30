"""任务二：用数组和消元法求实数线性方程组 Ax=b。"""

import numpy as np


def solve_system(A, b):
    """返回解的类别、一个特解、通解的方向向量和消元结果。"""
    A = np.array(A, dtype=float)
    b = np.array(b, dtype=float)
    if A.ndim != 2 or b.ndim != 1 or A.shape[0] != len(b):
        raise ValueError("A 必须是二维数组，b 的长度必须等于方程个数。")
    m, n = A.shape
    if m == 0 or n == 0:
        raise ValueError("方程个数和未知数个数必须大于 0。")
    if not np.all(np.isfinite(A)) or not np.all(np.isfinite(b)):
        raise ValueError("请输入有限的实数。")

   
    M = np.zeros((m, n + 1))
    M[:, :n] = A
    M[:, n] = b
    eps = 1e-10    # 浮点计算有误差，绝对值很小的数按 0 处理。
    
    for i in range(m):
        scale = np.max(np.abs(M[i, :n]))
        if scale > 0:
            M[i] = M[i] / scale

    pivot_columns = []    
    row = 0
    for column in range(n):
        if row == m:
            break
        
        pivot = row
        for i in range(row + 1, m):
            if abs(M[i, column]) > abs(M[pivot, column]):
                pivot = i
        if abs(M[pivot, column]) < eps:
            continue

        
        temp = M[row].copy()
        M[row] = M[pivot]
        M[pivot] = temp
        M[row] = M[row] / M[row, column]

      
        for i in range(m):
            if i != row:
                factor = M[i, column]
                M[i] = M[i] - factor * M[row]
        pivot_columns.append(column)
        row += 1

   
    for i in range(m):
        if np.max(np.abs(M[i, :n])) < eps and abs(M[i, n]) >= eps:
            return "无解", None, [], M

    
    x = np.zeros(n)
    for i in range(len(pivot_columns)):
        x[pivot_columns[i]] = M[i, n]
    if len(pivot_columns) == n:
        return "唯一解", x, [], M

   
    directions = []
    for column in range(n):
        if column not in pivot_columns:
            v = np.zeros(n)
            v[column] = 1
            for i in range(len(pivot_columns)):
                v[pivot_columns[i]] = -M[i, column]
            directions.append(v)
    return "无穷多解", x, directions, M


def show_solution(A, b):
    kind, x, directions, M = solve_system(A, b)
    print("\n消元后的增广矩阵（显示六位小数）：")
    print(np.round(M, 6))
    print("解的类别：", kind)
    if kind == "无解":
        print("出现了左边全为 0、右边不为 0 的矛盾方程。")
        return
    if kind == "唯一解":
        for i in range(len(x)):
            print(f"x{i + 1} = {x[i]:.6f}")
    else:
        print("一个特解：", np.round(x, 6))
        print("通解为：")
        for i in range(len(x)):
            expression = f"x{i + 1} = {x[i]:.6f}"
            for j in range(len(directions)):
                coefficient = directions[j][i]
                if abs(coefficient) > 1e-10:
                    expression += f" {coefficient:+.6f} * t{j + 1}"
            print(expression)
        print("t1 到 t" + str(len(directions)) + " 为任意实数。")
    # 代回原方程，观察结果是否与 b 一致。
    print("特解代回得到 A @ x =", np.round(np.array(A) @ x, 6))
    print("原来的 b =", np.array(b, dtype=float))


def read_positive_integer(prompt):
    while True:
        try:
            value = int(input(prompt))
            if value > 0:
                return value
        except ValueError:
            pass
        print("请输入一个正整数。")


def main():
    print("求解实数线性方程组 Ax=b，方程个数和未知数个数可以不同。")
    print("例如 x1+x2=3，应输入 1 1 3。")
    m = read_positive_integer("请输入方程个数：")
    n = read_positive_integer("请输入未知数个数：")
    A = np.zeros((m, n))
    b = np.zeros(m)
    for i in range(m):
        while True:
            text = input(f"请输入第 {i + 1} 个方程的 {n} 个系数和常数，用空格分隔：")
            try:
                values = np.array(text.split(), dtype=float)
                if len(values) == n + 1 and np.all(np.isfinite(values)):
                    A[i] = values[:n]
                    b[i] = values[n]
                    break
            except ValueError:
                pass
            print(f"请输入 {n + 1} 个有限实数。")
    show_solution(A, b)


if __name__ == "__main__":
    main()
