"""全项目 Python 语法检查 + 跨模块引用一致性检查。

除了语法，还检查一类容易漏的错误：
**把模块级函数当成实例方法调用**（写 self.func(...) 但 func 在模块里）。
这种错误语法上完全合法，只在运行时抛 AttributeError ——
本项目就踩过一次（_serve_grid_blob）。
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
while not (ROOT / "app" / "server").is_dir() and ROOT.parent != ROOT:
    ROOT = ROOT.parent

files = sorted(p for p in (ROOT / "app").rglob("*.py")
               if "__pycache__" not in str(p))

print("=" * 72)
print(f"Python 语法检查（{len(files)} 个文件）")
print("=" * 72)

syntax_bad = []
trees = {}
for p in files:
    try:
        src = p.read_text(encoding="utf-8")
        trees[p] = ast.parse(src, filename=str(p))
    except SyntaxError as e:
        syntax_bad.append((p, e))
        print(f"  ❌ {p.relative_to(ROOT)}  {e.msg} (第 {e.lineno} 行)")

if syntax_bad:
    print(f"\n语法错误 {len(syntax_bad)} 处")
    sys.exit(1)
print(f"  ✅ 全部 {len(files)} 个文件语法正确")

# ---------------------------------------------------------------- 方法调用检查
print()
print("=" * 72)
print("跨模块引用检查：模块级函数被误当实例方法调用")
print("=" * 72)


def module_level_names(tree) -> set:
    """模块顶层定义的函数/类/赋值名。"""
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target,
                                                             ast.Name):
            names.add(node.target.id)
    return names


problems = []
for p, tree in trees.items():
    mod_names = module_level_names(tree)
    # 找出本模块里定义的类
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        class_methods = {n.name for n in node.body
                         if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        # 类里 self.xxx(...) 的调用
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "self"):
                name = sub.func.attr
                if (name in mod_names and name not in class_methods
                        and not name.startswith("__")):
                    problems.append(
                        f"{p.relative_to(ROOT)}:{sub.lineno}  "
                        f"类 {node.name} 里写了 self.{name}(...) ，"
                        f"但 {name} 是**模块级函数**，不是方法")

if problems:
    for x in problems:
        print(f"  ❌ {x}")
    print()
    print("  → 修法：把 self.xxx(...) 改成 xxx(...)，"
          "或把 handler 实例显式传进去")
    sys.exit(1)
print("  ✅ 未发现此类错误")
print()
print("=" * 72)
print("全部通过 ✅")
print("=" * 72)
