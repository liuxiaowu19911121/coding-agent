# Coding Agent Runtime 通用编码规范（示例）

## 绝对导入
- 使用 `from src.xxx import yyy`，禁止相对导入
- 测试导入 src 也走绝对路径

## 异常处理
- 禁止裸 `except Exception:`（除明确需要 blind catch 的场景）
- 优先精确捕获 `ValueError` / `KeyError` 等

## TypedDict 访问
- TypedDict 用下标访问：`entry["timestamp"]`
- 禁止属性访问 `entry.timestamp`

## 契约不可变
- `src/contracts.py` 默认不可修改
- 若需修改，需 reviewer 明确放行

## 依赖声明
- 引入第三方库必须在 `---REQUIREMENTS---` 块中声明 PyPI 包名