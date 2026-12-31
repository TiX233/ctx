# tests 验证框架

本目录包含 `ctx/co_trans.py` 的自动化验证。旧翻译器 `ctx/coro_translater.py` 的遗留文本回归文件（`input1..6.c`、`*.check`、`compare_local_var_check.py`、`test_translator_regressions.py`）仍保留供回退/对照；**新翻译器的权威门禁是 `test_co_trans_*.py`**。

安全模型、支持子集与限制见 [docs/翻译脚本安全与验证.md](../docs/翻译脚本安全与验证.md)。

## 1. 快速运行

要求：Python 3.8+（仅标准库）。编译运行、真实 ltx、随机差分与示例夹具需要 C99 编译器（默认查找 `CC`、`gcc`、`clang`、`cc`）；找到才会执行，否则对应测试明确 skip。

```powershell
# 新翻译器完整门禁（推荐）
python -m unittest discover -s tests -p "test_co_trans_*.py" -v

# 全部测试（含旧翻译器遗留的 4 项回归）
python -m unittest discover -s tests -v

# 分层运行
python tests/test_co_trans_unit.py -v         # 单元/诊断/计划断言（无需 C 编译器）
python tests/test_co_trans_cli.py -v          # CLI、-L、原子写、清理、--line/--check/--explain
python tests/test_co_trans_compile.py -v      # 真实 gcc 编译运行 + 栈污染，-O0/-O2
python tests/test_co_trans_real_ltx.py -v     # 可选真实 ltx/ctx 虚拟时钟集成
python tests/test_co_trans_property.py -v     # 随机差分（同步参考 vs 协程）
python tests/test_co_trans_examples.py -v     # 仓库 examples 副本翻译/结构回归
```

环境变量（随机差分）：

- `CO_TRANS_FUZZ_CASES`：用例数，默认 50；设为 1 可快速复现单个 seed。
- `CO_TRANS_FUZZ_SEED`：基础 seed，默认 0；用例使用 base、base+1、…。
- `CO_TRANS_FUZZ_KEEP=1`：连通过的工作区也保留（默认仅失败时保留并打印路径）。

本机最近一次结果（Windows、Python 3.10.6、gcc 8.1.0 MinGW-w64）：新门禁 **293 项（292 通过，1 项 Windows 平台限制性跳过）**；其中单元/诊断 204 项、CLI 39+1 skip、编译运行层 30 项（14 个 fixture × -O0/-O2 + `--line` 对照）、真实 ltx 层 2 项、随机差分 11 项测试（默认 50 个 seed 全部通过，累计 250 个 seed 验证）、示例回归 6 项；全仓库测试（含旧脚本遗留 4 项）共 **297 项（296 通过，1 项跳过）**。`--line`/跳过原因等以实际输出为准。

CI 建议：至少有 Python 的环境运行单元/CLI；有 gcc 的 Linux/Windows 环境运行全部。无编译器时 skip 不构成编译验证。

## 2. 测试层次

### 2.1 单元与诊断（`test_co_trans_unit.py`）
通过公共 API `translate_source()` 检查（不依赖 C 编译器）：
- 词法/预处理边界（注释、字符串、字符、续行、CRLF、条件编译、宏拒绝）；
- 源注释范围：仅 async 函数体（`_cocb_`）内的注释保留（内容原样，挂起调用/条件等重写位置上的注释会移到相邻语句或恢复块处）且不参与关键字/改写/步数，函数体之外的顶层/普通函数/main 注释不复制；
- `_async` 顶层识别、签名/参数/存储类（`static` 传播内部链接、`extern` 不传播、`inline` 剥离）；
- 语句/声明/四种挂起形态；
- 标识符保护（成员、tag、标签、goto 目标、类型、字面量、注释、全局遮蔽）；
- 提升决策（CFG 活跃性、循环回边、switch fallthrough、goto、await 声明接收者、地址逃逸、数组、for-init 作用域）；
- 地址逃逸精度与跨挂起模型（input7 死地址值、读取载体仍保守、await 实参/普通调用/循环回边、`_var_local` 对应边界、数组退化、下标副作用不被死值优化吞掉）；
- `_var_local` 安全通过与拒绝；
- 独立安全审查回归（括号声明符、宏体自由引用/stringize/paste/宏符号别名、模板/运行时敏感宏名碰撞、static 形参同名等）；
- 错误码/位置；生成结构不变量（无残留关键字、step/case/label 双射、恢复标签后有合法 C 语句、`--line` 合法性、必要标签与告警清理）。

### 2.2 CLI 与 IO（`test_co_trans_cli.py`）
子进程/公共 `main()`：
- 单文件、`-L`（BOM/注释/引号/相对路径/去重保序/错误定位）；
- 输出命名、include 与 `CTX_CO_*` guard；
- 无 async 清理陈旧输出；`--check` 不写不删；
- 翻译失败/批量失败不写任何输出、旧输出保持；成功批量全有或全无；
- 输出路径冲突（`foo.c` 与 `foo.h`）、不安全 basename、只读/写入失败、临时文件清理；
- `--line`、`--explain`、`--quiet`、退出码/stdout/stderr。
- Windows 上有一项仅 POSIX 可创建“引号/反斜杠/换行文件名”的用例会 skip；同一边界在 Windows 另以非法路径验证 E1001。

### 2.3 真实 C 编译运行（`test_co_trans_compile.py` + `tests/fixtures/`）
每个 fixture 是自包含 C 程序。测试将它复制到临时目录、用新翻译器 CLI 生成、再以严格参数编译运行：
`-std=c99 -Wall -Wextra -Werror -pedantic`，在 `-O0` 与 `-O2` 各跑一次。fixture 自带断言与 `PASS <name>` 标记，并检查虚拟时钟、调度步数、对象/帧池分配释放、`run_out` 与运行时错误计数。

`tests/support/ctx_test_runtime.{h,c}` 是独立的确定性测试运行时：
- 单线程虚拟时钟、就绪 FIFO、定时器、父子协程、`delay_ticks`/`wait_topic`、对象/帧池与统计；
- 每次调度回调前对 C 栈做 poison。若翻译器把跨挂起仍需使用的变量留在栈上，恢复后会读到毒化字节，从而在运行期暴露，而不是靠“旧栈值碰巧还在”通过；
- 不是生产运行时，不替代真实 ltx/ctx，只覆盖生成代码所需核心契约。

覆盖场景（见 `fixtures/01..14`）：参数/返回值/结构体/指针、await 接收者与丢弃、for/while/do/continue/break/return、switch fallthrough、goto/label、`_await_static` 复用、多根任务、自定义 retval/no-free（含忽略返回值时的状态清理）、标识符保护、数组/地址逃逸、`_var_local` 安全模式、`--line`、`wait_topic` 成功/超时、`static async` 内部链接与原函数引用。

**新增 fixture**：在 `tests/fixtures/` 放自包含 `.c`（可选子目录放可选层，不被主类自动收集）；顶部 `#include "ctx_test_runtime.h"`；在所需 typedef/宏/辅助函数之后、首个 `_async` 之前 include 自己的 `.c.coro.h`；末尾 include `.c.coro`；提供 `main`，成功时退出 0 并输出 `PASS <stem>`。测试自动发现顶层 fixture。若新增依赖外部类型的 fixture，应确保运行时头已定义所需类型或在 fixture 中提前定义。

### 2.4 随机差分（`test_co_trans_property.py` + `tests/support/program_gen.py`）
固定 seed 生成合法的双模 C 程序：单个 `_async void root(void)` 根任务 + 多个简单 async helper，包含循环、if/else、switch/fallthrough、await 声明/赋值/丢弃、`_yield`、嵌套调用、局部提升、成员/局部同名、地址逃逸等；同一源文件：
- 同步参考：`-DCTX_TEST_SYNC`，不包含生成物，直接调用原 `root()`；`_await` 等空宏退化为同步调用；
- 协程版本：正常翻译并由确定性运行时调度（零参根任务用 `_co_root(NULL, NULL)` 启动，避免 `-pedantic` 对 `##__VA_ARGS__` 的空参数扩展告警；带参 `_start_async` 由固定 fixture 覆盖）。

两者 stdout 与退出码必须逐字节/完全一致。失败时打印 seed、保留工作区路径和源文件，可直接复现。生成器有针对覆盖率的自测（固定 seed 分布、特性覆盖）。

### 2.5 示例回归（`test_co_trans_examples.py`）
把 `examples/events_cmake_win/main.c`、`examples/mutex_cmake_win/main.c` 和 Keil `app_btn.c`/`app_led_blink.c` 复制到临时目录翻译，不覆盖仓库现有 `.coro`、不运行无限调度器；校验翻译成功、无活动异步关键字残留、关键结构；在工具允许时做编译-only 检查。

### 2.6 真实 ltx 集成（`test_co_trans_real_ltx.py` + `tests/fixtures/real_ltx/smoke.c`）
可选层：将同一份 fixture/生成物用真实 `examples/ltx/ltx.c` + `ctx/ctx.c` 配合测试专用虚拟时钟配置编译运行，在 `-O0`/`-O2` 下断言与独立运行时相同的 15 个事件轨迹和 tick=22。缺少必要依赖时清晰 skip，不影响独立运行时门禁。核心库历史 `unused-parameter` 告警仅在编译真实库文件时按文件放宽；生成代码与 fixture 仍使用严格告警。

### 2.7 旧测试与历史资产
- 旧 `test_translator_regressions.py` 仍测试旧 `coro_translater.py`，不覆盖新翻译器。
- 旧 `input1..6.c` 不是自包含可编译程序；其 `.local_var.check` 基线由旧翻译器生成并已同步到当前旧实现，仅用于旧脚本对照，不应作为新实现基准。
- 新的编译/属性测试始终用当前新翻译器重新生成 `.coro`，不依赖仓库里已有的旧生成物。
- 开发期的旧脚本缺陷审计与运行时调研不随仓库发布；发布文档只描述已落地行为。

## 3. 已知限制与测试边界
- 测试不能替代形式化正确性证明；覆盖受支持子集限制。宏展开/头文件 typedef 等边界见安全文档。
- 明确不在安全保证内的边界（详见安全文档）：宏不展开；头文件宏与 typedef 不可见；头文件 typedef 的 `T (x);`/`T (x), y;`/`T (*p);` 与函数调用/逗号/乘法存在天然歧义；`##` 合成局部变量名、包装 `offsetof` 的宏、头文件 `assert`/日志宏的 stringize 等可能产生静默差异；`a * b;` 声明/表达式歧义。编写 async 代码时应避开这些写法。
- 真实 ltx/ctx 多核、中断与平台适配不由独立运行时覆盖；真实 ltx 层是单核/单线程虚拟时钟集成，其余平台冒烟需在目标工程验证。
- 随机生成器只生成支持子集；不能替代负向拒绝测试。
- 无 C 编译器时 compile/real_ltx/property 测试会 skip；这不是完整验证。
- 栈 poison 依赖编译器/平台栈布局，是暴露漏提升的强辅助手段，不是形式化保证；静态 plan/活跃性测试和独立审查同样重要。
