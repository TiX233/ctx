#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Copyright (c) 2026, realTiX
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (see LICENSE).

"""CTX 无栈协程 `_async` 源到源翻译器（co_trans.py）。

这是一个 **单文件、仅依赖 Python 3.8+ 标准库** 的翻译器，用来把带有 `_async` 标记的
C99 函数翻译成基于 `ctx.h` / 模板 V2.2 的状态机代码。旧的 `coro_translater.py`
保留不动，本文件是安全重构版。

===============================================================================
用法
===============================================================================

    python co_trans.py FILE.c [--line] [--check] [--explain] [--quiet]
    python co_trans.py -L LIST.txt [--line] [--check] [--explain] [--quiet]

* `FILE.c`：翻译单个 C 文件。
* `-L LIST.txt`：批量翻译。LIST 为 UTF-8（可带 BOM），空行和 `#` 开头的行忽略，
  支持单/双引号包裹路径，相对路径相对于 LIST 所在目录，重复路径去重并保持顺序。
* 输出命名沿用旧契约：`os.path.splitext(input)[0] + ".c.coro"` 与 `.c.coro.h`，
  `.coro` 第一行是 `#include "<coro.h 的 basename>"`。
* `--line`：在生成的实现中插入 `#line <原始行号> "<源 basename>"`，不改变语义，
  生成 C 仍然合法。
* `--check`：只分析/生成/自检，不写任何文件，也不清理陈旧输出。
* `--explain`：向 stdout 打印每个 async 函数的分析摘要（提升变量、挂起点等）。
* `--quiet`：抑制 `Generated:` 等成功信息（显式 `--explain` 仍输出；错误仍到 stderr）。
* **失败毒化（默认，非 --check）**：源文件读取/解码成功且输出冲突检查通过后，若翻译阶段
  抛 TranslationError（E2xxx/E3xxx/E4xxx，含 clean E3013、内部错误 E4001），则把
  `.coro` 与 `.coro.h` **原子替换为毒化输出**再让失败对调用方可见（CLI exit 1 /
  translate_file 抛原始错误 / coro_build failed++）。毒化文件首行以
  `/* CTX_CO_TRANSLATION_FAILED` 开头（公开常量 `POISON_MARKER`），含完整诊断注释与单行
  `#error`（主诊断 code/位置/原因）；两文件各自独立毒化、互不 include，避免重复报错。
  注释按 ≤1000 列折行（超长路径/诊断不丢字符，续行仍在块注释内），`#error` 单行
  ≤约 807 字符、压成单行且中和单/双引号、`/*`、`*/`、`//`、控制字符与行尾反斜杠，
  避免路径/诊断中的引号或 50KB 诊断造成词法错误、长行截断；两文件都必然在 #error 处失败。
  读取/解码失败、-L 列表/缺文件、输出路径冲突/不安全 basename、`--check`、成功翻译（含
  成功无 async 清理旧输出）**不毒化**；毒化写入本身 I/O 失败报 E1001（原诊断在前、E1001
  在后）并回滚，绝不覆盖源文件。
* **批量 -L 失败语义**：读取阶段任一失败仍不写任何输出（也不毒化）；读取全部成功后，
  成功项（含无 async 的陈旧输出清理）与失败项的毒化输出组成**同一次原子提交**，失败项
  各自毒化、聚合诊断、exit 1，成功项正常落盘。若提交 I/O 失败（如目标为目录）整体回滚，
  报 E1001 并同时保留原始翻译诊断。批量失败时 stdout 仍按序报告已提交成功项的
  `Generated:`/`No async functions:`，Summary 明确 `... failed, ... poisoned`；单文件
  失败 stdout 为空；`--check` 失败不写不删不毒化且 stdout 不打印 Generated/摘要；
  `--quiet` 失败仍毒化、stdout 空、诊断在 stderr。

退出码：0 成功；1 读取/翻译/校验/IO 错误；2 argparse 用法错误。
无 `_async` 函数时不生成新文件；若同目录存在旧的 `.coro`/`.coro.h`，默认删除
（`--check` 除外），防止陈旧产物被 `#include`。

公开 Python API（供测试使用，稳定）：

    @dataclass(frozen=True)
    class Diagnostic:
        code: str; message: str; file: str; line: int; column: int
        severity: str = "error"

    class TranslationError(Exception):
        diagnostics: list[Diagnostic]

    @dataclass
    class TranslationResult:
        source_name: str
        functions: list[FunctionPlan]
        coro_source: str | None
        header_source: str | None
        generated: bool

    def translate_source(source: str, filename: str = "<memory>", *,
                         enable_line: bool = False) -> TranslationResult
    def translate_file(input_path, *, enable_line: bool = False,
                       check: bool = False) -> TranslationResult
    def output_paths(input_path) -> tuple[Path, Path]
    POISON_MARKER = "CTX_CO_TRANSLATION_FAILED"
    def main(argv: list[str] | None = None) -> int

`translate_source` 只分析并生成字符串，绝不写文件；`translate_file` 是可选封装，
默认会原子写入输出（`check=True` 时只分析、不写不删不毒化）；翻译阶段失败时毒化
`.coro`/`.coro.h` 后再抛原始 TranslationError。批量 CLI 读取全部源后，成功项与失败项
毒化输出一次原子提交；写入使用同目录临时文件 + `os.replace`，失败回滚并报 E1001。

===============================================================================
支持的语言子集（安全模型、完整限制与验证方法见 docs/翻译脚本安全与验证.md 与 tests/README.md）
===============================================================================

顶层：
* 普通 C 代码、注释、字符串、字符、预处理指令在**源文件**中原样保留，不参与改写
  （`.coro` 只包含生成代码，原文件通过末尾 `#include "xxx.c.coro"` 与生成代码组合）。
* **源注释范围**：async 函数体（`{...}` 内）中的源注释按原实现保留并随语句/表达式
  输出到 `_cocb_` callback（块/行注释、语句前/后、行尾、多行、表达式/实参 token 之间；
  只读不改写，不参与关键字识别、标识符改写、步数统计、宏/模板碰撞检查与生成后自检）。
  **async 函数体之外**的源注释（文件顶部、普通函数/main、函数签名、函数间）不复制到
  `.coro`/`.coro.h`；翻译器自己的元数据/模板/`/* fall through */` 注释保留。字符串/
  字符字面量逐字保留（其中形似注释的 `/*...*/`、`//` 是用户数据）。
* `_async` 必须是文件顶层一条声明的**首 token**，且必须是函数定义（不支持原型、
  函数指针、表达式、嵌套、条件编译中的定义）；`static _async` 非首 token 报 E3001。
  `_async static ...`（含 `_async static inline`）支持：`static` 传播到生成的
  `_cocb_`/`_co_` 定义与 `.coro.h` 原型（保持内部链接）；`_async extern ...` 接受但
  不传播（外部链接）；`inline` 剥离；`static` 与 `extern` 冲突或 `auto/register/typedef`
  等不支持的存储类组合报 E3002。static async 在 callback 顶部（用户局部声明之前、
  callback 自身无用户形参）生成 `(void)<func>;`，使源文件中原始 static 函数体被视为
  已使用，避免 `-Wunused-function`（`-Werror`），且不会被与函数同名的用户参数遮蔽。
* 宏定义/任何预处理指令（字符串/注释外）中出现 `_async/_await/_await_static/_yield`
  或 `_scope/_clean` 直接报错（不支持宏展开/宏隐藏 clean 关键字）；普通非 async 代码中
  出现活动挂起/`_async` token 报错（普通函数里的 `_scope/_clean` 同步宏用法保持原样）。
* 重复 async 名、生成符号 `_co_<name>`/`_cocb_<name>`/`_coval_<name>` 与源标识符冲突、
  `_coretval_`、`_ctxgen_*` 保留前缀冲突、源文件 `#define`/`#undef` 重命名或引用生成符号
  一律报错（E3008）。

函数签名：
* 返回类型：C 声明说明符（`static` 传播、`extern` 不传播、`inline` 剥离；
  const/volatile、基础类型、具名 `struct/union/enum`、未知 typedef 名）加指针
  星号/限定符。拒绝返回数组/函数/函数指针、`_Noreturn`、`_Atomic(...)`、内联类型定义。
  传统 `_async foo(void)`（隐式 int 返回）作为兼容特例按 `int` 处理。
* 参数：`(void)`/空 = 无参；必须具名；支持声明说明符 + 指针声明符；拒绝 `...`、
  数组、函数指针/函数参数、未命名参数、`_Atomic(...)`、类型定义、VLA。
* 参数名与函数内所有局部名必须函数级唯一（不允许嵌套/兄弟作用域重名）。
* 参数全部入帧；自动局部变量按第 8 节活跃性/地址逃逸分析决定是否入帧；`_var_frame`
  强制入帧；`_var_local` 强制留栈但必须通过安全校验。
* **const 处理**：入帧字段（参数/提升局部/`_coretval_`）去掉直接作用于被存储对象
  值的顶层 `const`（无指针时去掉声明说明符里的 `const`；有指针时只去掉最外层指针
  限定符里的 `const`，指针指向对象的 `const` 保留）；`restrict` 可去除。未提升的
  局部声明保持原类型（含 `const`）。wrapper 形参保持原类型。

async 函数体内语句：
* 复合语句、空语句、表达式语句；
* 局部声明：声明说明符 + 简单声明符（`*` 与每级指针限定符、标识符、可选数组后缀、
  可选初始化器、多声明符）；存储类 `static/extern/auto/register`；`_var_local`/
  `_var_frame` 互斥且不得与 static/extern 同用；`typedef`、局部 struct/union/enum
  定义、函数指针、函数声明/定义、位域、`_Generic`、`_Pragma`、`_Static_assert`、
  inline asm、`_Atomic` 等明确报错。
* 初始化器：普通表达式、`{}` 花括号初始化列表；提升的非数组变量用复合字面量
  `(TYPE){...}` 赋值；提升数组带任何初始化器报 E3011；未提升数组保留初始化器。
* `if/else`、`while`、`do...while`、`for`、`switch/case/default`、`break`、
  `continue`、`return`、`goto`、用户标签；非复合子语句生成时加花括号。
* `_scope { ... } _clean { ... }` 任务安全取消块（仅 async 体内；详见下文“任务安全取消”）。
* `return`：void 只能无表达式；非 void 必须有表达式，写 `_coretval_` 后跳转到
  `_ctxgen_end_<func>`；无用户 return 时不生成该标签。
* `goto` 目标必须在本函数内且标签唯一；标签/成员名/tag/类型名/字面量/注释不参与
  标识符改写；用户标签与标识符不得使用 `_ctxgen_` 前缀（E3008）。
* 不能安全处理的结构（局部 typedef、类型定义、内联汇编、`_Pragma`、`_Generic`、
  嵌套函数等）一律明确报错，不静默当表达式。

挂起（只支持以下语句形态，其他位置一律 E3005 并给提示）：
1. `_await IDENT(args);`、`_await_static(obj_expr) IDENT(args);`（无接收者）、`_yield();`
2. `<lvalue> = AWAIT_CALL;`（顶层单个 `=`；LHS 支持简单局部、成员/下标/解引用；
   LHS 在恢复后求值；简单局部 LHS 在 post 节点定义为该变量）
3. `<decl-specifiers> <declarator> = AWAIT_CALL;`（单声明符、自动存储、非数组、
   初始化器恰为整个挂起调用；支持 `_var_local`/`_var_frame`；`static`/`extern` 报错）
4. 任何其他包含挂起关键字的位置（条件、for 头、return、实参、嵌套表达式、复合赋值、
   LHS、多声明符、花括号内、数组初始化、`for` 初始化等）报错并给替代写法提示。

生成规则（模板 V2.2 兼容）：
* 每个挂起点在函数内从 1 连续分配 step；有挂起时 callback 开头生成
  `switch(co->step){ case N: goto _ctxgen_label_<func>_<N>; }`；无挂起不生成 switch。
* 恢复标签统一为 `_ctxgen_label_<func>_<N>: ;`（标签后必须有 C 语句，避免
  `label: }` / `label: case` / `label: 声明` 等 C99 非法代码）。
* 结束标签 `_ctxgen_end_<func>: ;` 仅在函数内确有用户 `return` 生成的 goto 时输出。
* 挂起前：`co->step = N; _co_<callee>(co, NULL, args...); return 0;`（`_await_static`
  第二参数为 `obj_expr`）。恢复后：
  - 有接收者：`#ifndef __ctx_customize_retval_<callee>` 从 `co->son->prv_data`
    的 `_coretval_` 取值；`#else` 调用 `__ctx_customize_retval_<callee>(co)`。
  - 无接收者但定义了 `__ctx_customize_retval_<callee>`：以
    `(void)__ctx_customize_retval_<callee>(co);` 表达式语句消费一次（`(void)` 防止
    `-Wunused-value`；等待类宏可能展开为 `cond; co->something = 0` 的多语句形式）。
  - `_await` 后：`#ifndef __ctx_customize_no_free_<callee>` 释放 `co->son->prv_data`
    与 `co->son`；`#endif`；然后 `co->son = NULL;`。`_await_static` 不释放只置空。
    **在 free 块之前**（retval/接收者完成后）生成 `if(co->son != NULL)
    co->son->father = NULL;`，`_await_static`/no-free 同样有此行，避免子对象完成后仍
    保留 stale father 链导致后续 destroy 静态子对象时回走已释放父链。
  - `_yield`：`co->step=N; ctx_coro_wake(co,0); return 0;` 后标签。
  - 未提升的声明初始化变量在恢复标签后直接初始化（保留 `const` 等类型）；提升变量
    在恢复标签后写帧字段。
* wrapper 与模板 V2.2 一致（分配失败处理、`ctx_coro_init`、参数复制、多核
  `flag_is_paused`/临界区、根任务 `ctx_coro_wake`、返回 `co`）。内部变量统一
  `_ctxgen_` 前缀（`_ctxgen_priv` 等）；模板形参名默认 `father`/`co`，若 async 体内
  出现 `co`/`father` 标识符，自动改用 `_ctxgen_father`/`_ctxgen_co` 避免冲突。
* 生成代码在 `-std=c99 -Wall -Wextra -Werror -pedantic` 下不引入翻译器自身告警：
  无挂起不生成 switch；无 return 不生成结束标签；`_ctxgen_priv` 未实际使用时补
  `(void)_ctxgen_priv;`（按实际生成路径判定，用户注释/字符串里的 `_ctxgen_priv`
  文本不算使用）；所有生成标签都确有引用；switch 的 case/default 前统一补
  `/* fall through */` 注释避免 `-Wimplicit-fallthrough`；static async 的 callback
  顶部补 `(void)<func>;` 保持原 static 函数体“已使用”避免 `-Wunused-function`。
* 取消状态机（仅当函数至少含一个 `has_suspend=true` scope）：callback 开头（step switch
  之前）生成 high-bit switch 检查前缀；无 `has_suspend` scope 的函数（无 scope 或仅无挂起
  scope）**完全不生成 clean 头部**（无 `if(high){return 0;}`、无 clean switch），生成器
  在 callback 中不引用/写入 `ctx_clean_num`（用户代码仍可合法读取公开字段）；其早退仅
  内联 clean 体、不写冗余状态。wrapper 在
  `co->step = 0;` 后仍初始化 `co->ctx_clean_num = 0;`。callback 正常结束不再生成有效
  `co->ctx_clean_num = 0;`，改为与 step 复位同风格的注释行
  `// co->ctx_clean_num = 0; // 复位清理状态`（所有 async 函数保留该注释；词法器跳过
  注释，不是有效代码/引用）；正常退出状态由各 scope 正常出口与 return/break/continue/
  goto 的内联清理恢复。
* 源注释处理：仅 async 函数体（`{...}` 内）的源注释保留——`render` 直接复制表达式源码
  切片（token 之间/行尾注释），`_flush_comments_before` 按 token 间隙输出语句前/后与
  块内独立注释，多行注释保留原文。函数体之外（文件顶、普通函数/main、函数签名、函数
  之间）的源注释不复制到生成物；只保留翻译器元数据 `/** ... */`、模板 `//`/`/* ... */`
  与 `/* fall through */` 注释。字符串/字符字面量原样保留；注释内容不参与关键字识别、
  标识符改写、步数统计、宏分析与自检（注释内含 `_await`/`#line`/`_ctxgen_priv` 等文本
  不会生效，也不会被改写）。
* `FunctionPlan.frame_fields` 仅列出参数与提升局部变量的字段文本；返回字段
  `_coretval_` 不列入其中。`StepInfo` 同时提供 `receiver_name` 与别名 `receiver`。
  `FunctionPlan.clean_scopes` 列出全部 `CleanScopeInfo`（默认空）；metadata `清理点:` 与
  `--explain` 的 `clean_scopes:` 展示 id/path/label/parent/line/column/has_suspend/
  forced_promoted。
* 生成后自检：重新词法分析生成输出，核对无活动异步/标记 token、step 集合与标签
  一一对应且从 1 连续、标签唯一且无未使用标签、提升字段存在且引用均为帧访问、
  头文件保护宏合法、`#line` 合法且转义安全、符号无冲突；clean 取消前缀位于所有 callback
  step switch 之前、has_suspend scope 的 case/id 赋值/clean label/末尾分支、非取消 scope
  无 label/case/id 赋值、wrapper 初始化保留、生成标签（step/end/clean/break/continue）
  唯一且引用闭合；自检要求 cancellable 函数保留 prologue，非 cancellable 函数 callback
  不生成 `co->ctx_clean_num` 引用/写入（允许用户代码读取公开字段），wrapper 初始化保留，
  结尾无有效 store 且存在复位清理注释行；失败报 E4001 且不写正常输出（翻译阶段失败默认
  写毒化输出）。
  自检失败绝不留下输出。

任务安全取消 `_scope { ... } _clean { ... }`（task-16）：
* 配对：`_scope` 后必须紧跟 `{...}`，随后必须紧跟 `_clean { ... }`（两者之间不得有分号/
  普通语句；clean 后可有普通空语句）。缺块/缺配对/多余 `_clean`/单独出现 → E3012；
  不能直接作为 if/else/while/do/for/switch 的无花括号子语句（含 label: 包一层）→ E3012，需
  `{ ... }` 包裹（源文件宏展开 `if(c) do{...}while(0); {...}` 会让 clean 脱离控制体）。
* `_scope`/`_clean` 是 async 体内保留关键字：作参数/局部/标签/async 函数名 → E3008；
  出现在表达式/挂起实参/声明初始化/普通语句位置 → E3012；clean 内出现 → E3013。
* 仅 `has_suspend=true` 的 scope 参与取消状态机（scope body token 区间含任一
  `_await/_await_static/_yield`，含嵌套 scope；向上闭包：父 scope 也为 true）。无挂起
  scope 活跃期间任务不可能被挂起/销毁：不写 `ctx_clean_num`、不生成 label/prologue case/
  high-bit 末尾逻辑，但保留 `_scope { ... } _clean { ... }` 正常形态，正常 fallthrough 与
  早退仍执行其 clean 体（早退时内联）。若整个函数没有任何 has_suspend scope（无 scope 或
  仅无挂起 scope），callback 完全不生成 clean 头部，生成器也不引用/写入 `ctx_clean_num`
  （用户代码中的字段读取原样保留）。
* 正常路径：进入 has_suspend scope body 首部写 `co->ctx_clean_num = <id>;`；fallthrough
  进入 `_clean { <label>: ; ... clean 体 ... }`；clean 末尾：
  - 非顶层：`if(co->ctx_clean_num & 0x8000) goto <parent_label>; else co->ctx_clean_num =
    <parent_id>;`（parent 必为 has_suspend scope）
  - 顶层：`if(co->ctx_clean_num & 0x8000){ co->ctx_clean_num = 0x8000; return 0; } else
    co->ctx_clean_num = 0;`
  无挂起 scope 正常结束不改变 `ctx_clean_num`。
* callback 前缀（仅 cancellable 函数，`(void)_ctxgen_priv;` 之后、step switch 之前）：
  `if(co->ctx_clean_num & 0x8000){ switch(co->ctx_clean_num & 0x7FFF){ case <id>: goto
  <label>; ... default: return 0; } }`。ctx_clean_num 因此永不指向无 case 的 scope。
  无 has_suspend scope 的函数完全不生成该头部（既无 switch 也无 `if(high){ return 0; }`）；
  生成器也不经回调形参访问 `ctx_clean_num`（用户代码读取公开字段不受影响）。
  label=`_ctxgen_clean_<func>_<path>`，id 按源码先序 1..N，path 为嵌套路径
  （1、1_1、1_2、2、2_1…），parent_id 为直接外层 scope id（顶层 0）；N 上限
  `MAX_CLEAN_SCOPES = 0x7FFF`（超出 E3015）。`CleanScopeInfo` 加入公共 API（id/path/
  label/line/column/parent_id/has_suspend/forced_promoted）；非取消 scope 的 label 字段仍
  记录但不在生成物发射。
* 完整 finally 早退：return（非 void 先写 `_coretval_`，void 无；仅当有活动 scope 时做
  清理）→ 内联所有活动 scope（含非取消 scope）clean 体（内→外，每个独立 `{ ... }`）→
  cancellable 函数再写 `ctx_clean_num = 0;`（非 cancellable 函数状态恒 0，不写冗余状态）
  → 正常结束路径 `goto end`。跨出 scope 的 break/continue → 内联被退出 scope clean
  （内→外）→ cancellable 函数恢复目标层最近活动 has_suspend scope id（无则 0）→
  `goto _ctxgen_break_<func>_<n>;` / `goto _ctxgen_continue_<func>_<n>;`；离开当前 scope
  层级的 goto → 内联被退出 clean → cancellable 函数恢复目标层最近 has_suspend id/0 →
  用户标签；同层 goto 与不跨 scope 的 break/continue 保持原样。`_scope/_clean` 正常块
  结尾的状态恢复逻辑不变。
  **注意**：`ctx.h` 中 `_scope` 展开为 `do`，字面 break/continue 会被 do-while 捕获，因此
  只有跨出至少一层 scope 的 break/continue 改写为生成 goto 标签（目标 loop/switch 共用
  稳定序号 n；break 标签在目标闭花括号之后，continue 标签在目标循环体末尾、闭花括号
  之前；仅实际被引用时输出，`: ;` 结尾），非跨 scope 保留字面 break/continue。return/
  goto 天然跳出 do-while，无需改写。内联副本抑制源注释/flush/#line/rendered_spans；
  正常 `_clean` 块保留注释与 `#line`。
* `_clean` 内限制（E3013）：禁止 `_await/_await_static/_yield/_async`、`_scope/_clean`、
  return、goto、用户标签、static/extern 局部、`_var_local/_var_frame`、越界 break/
  continue；允许普通同步语句、auto 局部（clean 内声明局部不强制提升）、本地 if/循环/
  switch；本地 switch 的 case/default 允许（内联副本随独立 switch 复制，不算重复标签），
  外层 switch 的 case 落入 clean 或 switch/case 不同 clean 深度 → E3014，clean 内无
  switch 的 case/default → E3013。goto 进入/跨入/兄弟 scope → E3014；goto 离开 scope
  允许（内联 clean）。
* clean 变量安全：仅当 scope.has_suspend 时，clean 体中引用、且声明在 clean lbrace 之前
  并且作用域覆盖 clean 的参数/auto 局部：参数已入帧；auto 局部强制提升并加入该 scope
  的 `forced_promoted`（仅 auto 局部变量名，不含参数/clean 内声明；即使本会被 liveness/
  escape 提升也记录）；`_var_local` 直接 E3007（原因含“在可取消 _clean 中被引用”）；强制
  提升数组带初始化器按 E3011（诊断注明因 clean 强制提升；可先声明后逐元素赋值或移出
  scope）；static/extern/全局跳过。无挂起 scope 不强制。正常 CFG 遍历 body 与 clean body。
* 源宏：PP 指令（跳过字符串/注释）出现 `_scope/_clean` → E3006（宏中隐藏 clean 关键字）；
  `#define` 名或替换体非形参引用 `ctx_clean_num/_scope/_clean` → E3008；`ctx_clean_num`、
  `_scope`、`_clean` 已加入模板宏敏感名。普通函数体中原样同步使用 `_scope/_clean` 不解析
  不报错。

自动提升与 `_var_local`（第 8 节）：
* 基于 CFG 的后向活跃性分析（保守过近似）：表达式中的引用尽量多算；控制流边只多
  不少；只有明确安全的简单局部纯赋值 `x = expr` 才把 LHS 记为 def（`x = x + 1` 的
  RHS `x` 仍是 use）；复合赋值/自增/成员/下标/解引用/嵌套赋值/逗号表达式按引用
  处理。挂起点拆成 pre（求值实参/obj）与 post（恢复后 LHS 求值 + 接收者定义）。
* 控制流建模：顺序、if/else、while、do-while、for（init/cond/iter/break/continue）、
  switch（分发边保守连接到所有 case/default 与结束节点；fallthrough 自然流动）、
  return、goto/标签、await/yield。
* 地址逃逸只在“取地址/数组地址退化后，地址可能跨越某个挂起”时触发（CFG 前向 may
  分析）。解析时为变量记录 address-escape 事件：
  - 一元 `&` 基对象：`&x`/`&(x)`→x、`&s.field`→s、`&arr[i]`→arr、`&buffer`→buffer、
    `&p->field`→p（保守）、`(cast)&x`→x（含 `(unsigned)&x`、`(int*)&x`、`(uint32_t)&x`
    等头文件 typedef）、`*&x`→x；`&*p` 取地址与解引用抵消不标，嵌套 `&` 各按 token
    独立处理。二元按位与 `a & b`、`a & (~b)`、`p & 3` 不标任何操作数；同表达式其他
    按值变量不因出现 `&` 被误标（`_await f(&x, y)` 只标 x，y 由普通活跃性决定）。
    `(cast)&x` 与 `(x) & y`、`f() & x`、`sizeof(int) & x` 按上下文区分：`)` 后的 `&`
    仅当括号闭合类型名时按一元处理，`f(...)`/`sizeof(...)`/`(x)` 为操作数结尾；未知
    头文件 typedef 的单标识符按类型名处理，`(global) & y` 可能多标（保守方向）。
  - 数组名在表达式中的使用（数组退化/取元素地址）；`sizeof`/`offsetof` 内不求值，不计。
  - **死地址值不提升**（用户 input7 验收口径）：地址值在挂起前已不再可观察的两种情况：
    (a) 纯取地址表达式（cast/括号 + 一元 `&` + 标识符与 `.`/`->` 成员链，**不含下标
        `[`**）被赋值/初始化到随后**从未被读取**的自动局部（如 input7 的
        `int a = &flag;`、`def = &abc;`）：该死存储不计事件；目标只要在任意位置被读取
        （`use(a)`、存入会被读取的指针/局部、作为实参等）就保留事件并保守传播。
    (b) 纯取地址表达式语句的值被丢弃（`&x;`、`(void)&x;`、`&s.f;`）：不产生地址事件；
        `.` 成员链只计算地址、不读取对象值，不记活跃性使用；`->` 链需读取根指针的值，
        保守保留根指针的活跃性使用（但地址仍不逃逸）。因此 input7 的 flag/abc 不提升，
        `while(c){ _await f(); &x; }` 与 `(void)&x;` 也不提升；`use(&x)`、`&x` 作为实参/
        赋值给会被读取的局部、`*&x`（含解引用）仍按普通事件提升。
    (c) 下标 `[...]` 内可能含调用/赋值/自增/逗号等副作用（如 `&arr[side(&arr)]`、
        `&arr[(gp = &arr, 0)]`）：**不走死值优化**，整个取地址仍按普通事件传播并保守
        提升数组；`int *p = &arr[2];` 即使 p 从不读取也不做死存储消除（下标地址形态）。
  - CFG 节点附 `escapes`：表达式语句、if/while/do/for 条件与 for 头、声明初始化、
    return、await pre 的实参+obj、assign-await post 的 LHS 等均按实际执行位置记录；
    前向 may 不动点 `escaped_out[n] = escaped_in[n] ∪ escapes[n]` 沿 succ 传播，循环
    回边/goto/分支自然覆盖。仅当变量位于某个挂起 post 的 `escaped_in` 且该挂起的
    `_await` token 仍在变量词法作用域内（`scope_start <= token < scope_end`）时
    `esc_cond=true`；因此：
    * 地址在最后一次挂起之后才取（如 input7 的 `abc`/`def=&abc`）或内层块在挂起前
      已结束 → 不提升/不拒绝；
    * `_await f(&x)`、地址在挂起前产生且其后仍有挂起（含 `use(&x)` 循环回边、存入会被
      读取的局部/传给普通函数）→ 提升/拒绝；
    * 地址值已死（见上）→ 不提升/不拒绝；仍保守的边界：地址存入会再被读取的局部
      （即使该指针在挂起时已死，如 `int *p=&x; p[0]=1; _await tick();`）→ x 仍提升；
      数组下标/退化在挂起前发生 → 保守作为事件；
    * `plan.address_escaped` 仅列实际跨挂起逃逸（需提升/拒绝）的局部变量，不等于所有
      取过地址的变量；数组仅在挂起前发生使用/退化才跨挂起（`_var_local int buffer[4];
      _await tick();` 未使用安全；`buffer[0]=1` 后再挂起按事件规则提升/拒绝）。
  - `_var_local` 使用二元按位 `&` 不会误触发地址逃逸。
* 自动变量入帧当且仅当：在某个 post 的 live-in 中；或 `esc_cond`（地址/数组退化跨
  挂起逃逸）；或 `_var_frame`；或所属 for-init 组因 for 作用域含挂起/存在 `_var_frame`
  而必须整体提升；或声明初始化挂起时在实参/obj 中自引用（为生成正确，保守提升）。
* `_var_local` 校验（失败 E3007）：位于任一 post 的 live-in；`esc_cond`（地址/数组退化
  跨挂起逃逸）；位于因挂起/`_var_frame` 必须提升的 for-init 中；声明初始化挂起时
  自引用。`_var_frame` 强制提升始终允许（除非类型/初始化形式受限）。在 CFG 中无法
  建模的构造一律在解析阶段报错，不静默放行。

===============================================================================
明确不支持 / 安全收紧（必须报错，不猜测）
===============================================================================
* 不做宏展开；不处理包含文件；宏定义/指令含异步关键字报 E3006；`#if` 条件中的
  `_async` 定义报 E3001；async 函数体内的任何预处理指令报 E3006；条件编译不配对
  报 E3006。
* 文件内宏安全校验（E3006/E3007，诊断指向 `#define` 指令位置并含宏名/变量/调用行）：
  - 若某宏在 async 函数中被实际使用（按定义/undef 先后取使用点活动定义，并沿源宏链
    传递），其替换体自由标识符命中**使用点词法可见**的 auto 局部/参数（params +
    locals_order 中 `scope_start <= use_tok.start < scope_end`、storage auto 的变量；
    不依赖该变量是否已被普通 token 活跃性/地址分析 promoted）→ 命中普通 auto 局部/参数
    报 E3006；命中 `_var_local` 报 E3007（宏体不会随留栈/改写更新，可能绑定同名全局或
    跨挂起失效）。建议把局部作为宏实参传入或展开宏。未使用宏、仅普通函数使用、宏定义
    在使用点之后、宏形参名/成员名、局部块已结束（使用点不可见，宏应绑定同名全局）均
    不误报；`#define G g` 引用全局且使用点无同名可见局部允许。这闭合了“宏体引用局部不
    被活跃性看到 → 不提升 → 也不检查”的鸡生蛋缺口（含 clean 内宏引用与 `_var_local`）。
  - 函数宏形参在替换体中被 `#`/`##` 直接或经宏链 stringize/paste，且 async 函数调用
    时对应实参引用帧驻留变量（会被改写为 `_ctxgen_priv->x`）→ 报错；非帧栈局部/全局/
    字面量实参、普通（非 #/##）宏形参允许；GNU `, ##__VA_ARGS__` 逗号消去不算粘贴。
    覆盖一层高阶宏（`CALL(S, x)` 中 OUTER 以形参作宏名调用 S）；更多层高阶传递不分析。
  - 头文件中的宏（如 assert/日志宏）不在本文件 `#define` 集合中，无法检测（文档边界）；
    宏名/记号拼接后形成的间接引用、宏参数作为 `#if` 条件等也不分析。
  - 源文件 `#define` 的定义名/替换体非形参标识符及 `#undef` 名命中生成符号
    `_co_<fn>`/`_cocb_<fn>`/`_coval_<fn>` → E3008；`#include` 路径、字符串/注释内文本、
    其他宏名、`#ifdef/#ifndef/#if defined` 条件判断不报错。宏拼接生成符号名
    （如 `_co_ ## f`）不在静态识别范围。
* 源文件活动宏与生成模板/运行时标识符碰撞（E3008，fail-closed）：生成代码会直接拼写
  `co`/`father` 形参、`coro_stu` 的 `son`/`prv_data`/`step`/`something`/`flag_is_paused` 成员、
  `coro_stu`/`uint8_t` 类型、`ctx_mem_alloc`/`ctx_mem_data_alloc`/`ctx_mem_free`/
  `ctx_mem_data_free`/`ctx_coro_init`/`ctx_coro_wake` API、`_LTX_CRITICAL_INTO`/
  `_LTX_CRITICAL_OUTO`/`ltx_cfg_CORE_NUM` 多核宏；这些 token 一旦被源宏展开会直接破坏
  生成 C（连 `co->father` 这类成员名也会被替换）。检查方式：以源文件 `#include` 的
  生成 `.coro.h`/`.coro` 位置为生效点（未显式 include 时按文件末尾保守计），某敏感名的
  最后一个 `#define/#undef` 在生效点为 `#define` 即报错（诊断指向该 `#define` 行，含宏名
  与 `#undef`/重命名提示）。在生效点前 `#undef` 掉的宏、单独 `#undef co`、`#include`
  路径、字符串/注释、`#ifdef/#ifndef/#if defined` 条件判断、`#define co_value` 等非精确
  同名、`#define MAX(a,b)` 等普通宏、`NULL`（标准宏，正常定义与生成代码兼容）及
  `__ctx_customize_retval_*`/`__ctx_customize_no_free_*` 客制化宏均允许；`#define FATHER father`
  这类宏名不同但替换体含模板名的宏不因本规则拒绝（若在 async 中使用且自由名命中帧变量，
  仍由 P0-2 规则 E3006 处理）。头文件里的同名宏不在源文件 token 中，属文档边界。
* 不支持带括号声明符（fail-closed）：收集文件顶层 typedef 名（含匿名 struct/union/enum、
  多声明符、函数指针 typedef；跳过花括号成员与函数体）后，文件内 typedef 下的
  `T (x) = 1;`、`T (x);`、`T (x), y;`、`T *(*p);` 进入声明解析并报 E3004。未知（头文件）
  typedef 下，赋值形态 `T (x) = 1;`、`foo() = 1;`（含 for 头/条件/return）等调用形态
  LHS 与 `T *(*p);` 指针+括号形态也报 E3004。**残余边界**：未知头文件 typedef 的纯
  `T (x);`（无初始化）、`T (x), y;`、`T (*p);` 与函数调用/逗号表达式/乘法在语法上
  不可判定（本工具不读头文件、不做预处理器），仍按表达式接受；请改写为普通声明 `T x;`
  并避免括号声明符。普通 `use(x);`、`f(x);`、`(x) = 1;`、`a[i] = 1;`、`*p = 1;` 仍允许。
* 不预处理器求值；不处理 `#if`/`#ifdef` 对普通函数体的条件语义（原样保留）。
* 不支持普通代码中的反斜杠续行（E2001）；仅支持预处理指令、字符串/字符常量、
  注释中的续行。
* 不支持局部 typedef / 局部 struct/union/enum 定义 / VLA / 函数指针局部变量或参数 /
  可变参数 async 函数 / `_Atomic` / 内联汇编 / `_Pragma` / `_Generic` /
  `_Static_assert` / 嵌套函数定义 / 位域等。
* 不支持在 `for` 头、条件、return、实参、复合赋值、LHS、多声明符、花括号初始化、
  数组初始化等位置出现挂起关键字。
* 数组大小表达式只拒绝引用当前函数活动局部/参数的 VLA；引用外部常量/宏时交由
  C 编译器最终校验是否为 ICE（与规格一致，属于已知限制）。
* `switch` 分发边保守连接到所有 case/default/结束点；不精确模拟 case 值。
* 表达式只做保守语法/使用分析，不做完整 C 类型检查；类型错误由 C 编译器报告。
* 调试 `#line` 仅用于诊断映射，不保证逐 token 与原始行对应。
* 生成符号 `_co_<fn>`/`_cocb_<fn>`/`_coval_<fn>` 的 E3008 冲突只在源文件**声明/定义**
  同名符号时报告：文件级变量/函数/原型、async 函数内局部/参数、重复 async 名、
  用户 `struct/union/enum _coval_<fn> {...}` 标签定义、文件级 enum 常量、源文件宏
  `#define`/`#undef` 生成符号；而
  `struct/union/enum` 成员名、普通（非 async）函数内局部/参数、调用
  `_co_<fn>(...)`（如 main 直接启动协程）、引用 `struct _coval_<fn>` 类型、
  `#include`/字符串/`#ifdef` 中的符号文本均为允许用法。
* `offsetof(type, member)` / `__builtin_offsetof(type, member)`：当调用恰有两个顶层
  实参且首参为类型样式时，整个实参括号内按 C 宏的成员设计器语义处理——不参与活动
  局部解析/改写、取地址标记与活跃性使用提取（因此成员名与提升局部同名也不会被改写）。
  该识别把这两个名字视为标准 offsetof 宏/内建；同名普通函数调用（首参非类型样式）
  仍按普通表达式处理。数组下标等位置若引用活动局部，原 C 本身就不是整数常量表达式，
  由编译器报错。
* 环境变量 `CO_TRANS_DEBUG=1` 时，内部错误（E4001）会额外向 stderr 打印 traceback。

===============================================================================
错误码（稳定；消息为中文，CLI 以 `file:line:column: error [CODE]: message`
及源代码行摘要输出）
===============================================================================
E1001 读取/解码/写入/输出路径冲突/不安全 basename/原子替换错误（含毒化写入失败并回滚；
      不毒化源读取/冲突错误；毒化失败时保留原始翻译诊断在前、E1001 在后）
E2001 词法错误（未闭合注释/字符串/字符、非法续行、非法字符）
E3001 `_async` 用法不支持（非定义、非首 token、嵌套、原型、条件编译中、非 async 区）
E3002 函数签名/返回类型不支持（含冲突存储类、自动/寄存器存储类、函数指针/数组返回等）
E3003 参数声明不支持 / 重名 / 缺名
E3004 语句/声明语法不支持或无法解析（局部 typedef/类型定义、函数指针局部、
      带括号声明符、调用形态赋值 LHS、内联汇编、`_Generic`、`_Pragma`、
      `_Static_assert`、不支持的表达式语法等）
E3005 挂起形式不支持（位置/形态/嵌套/非 async 代码中的挂起 token）
E3006 预处理指令/宏含异步关键字或 `_scope/_clean`、async 函数体内预处理指令、条件编译
      不匹配、文件内宏替换体自由引用使用点可见的局部/参数、#/## stringize/paste
      帧驻留实参
E3007 `_var_local` 安全性校验失败（含被源文件宏替换体自由引用）
E3008 名称/符号冲突或保留标识符冲突（含 `_ctxgen_`、`_coretval_`、生成符号冲突、
      重复 async 名、参数-局部/局部-局部重名、源文件宏 #define/#undef 生成符号、
      源文件活动宏与生成模板/运行时标识符碰撞、`_scope/_clean` 作参数/局部/标签/函数名、
      宏体引用 `ctx_clean_num`）
E3009 变量声明/存储类/`_var_*` 冲突，static/extern+await 初始化，VLA，声明缺类型等
E3010 控制流错误（goto 目标缺失、重复标签、break/continue 上下文、return 类型不匹配）
E3011 提升变量初始化形式不支持（提升数组带初始化/字符串初始化/空初始化列表等）
E3012 `_scope`/`_clean` 语法/配对/位置错误（缺块、缺配对 `_clean`、多余 `_clean`、
      `_scope` 无 `_clean`、中间分号、作为 if/else/while/do/for/switch 无花括号子语句、
      `_scope/_clean` 出现在表达式/实参/初始化等非语句位置）
E3013 `_clean` 内容不支持（`_await/_await_static/_yield/_async`、嵌套 `_scope/_clean`、
      return/goto/用户标签/static/extern/`_var_local/_var_frame`、越界 break/continue、
      无 switch 的 case/default 等）
E3014 scope 控制流跨越不支持（goto 进入/跨入/兄弟 scope、外层 switch 的 case 落入
      clean、switch 与 case 不在同一 clean 作用域深度等）
E3015 clean 编号/资源限制（scope 数超过 `MAX_CLEAN_SCOPES = 0x7FFF` 等）
E4001 生成后自检失败或内部生成错误（不写正常输出；翻译阶段失败默认写毒化 #error 输出）

唯一规格解释说明：第 7 节“每个挂起点分配全局递增 step（从 1）”与第 10 节“每个函数
的 step 集合…连续从 1 开始”结合模板 V2.2/旧输出，实现为**每个函数内按源码顺序从 1
连续编号**（不跨函数累计）。这是让每个 `co->step` 状态机与 case 集合自洽的唯一方式。
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import os
import re
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

__all__ = [
    "Diagnostic",
    "TranslationError",
    "StepInfo",
    "CleanScopeInfo",
    "FunctionPlan",
    "TranslationResult",
    "MAX_CLEAN_SCOPES",
    "POISON_MARKER",
    "translate_source",
    "translate_file",
    "output_paths",
    "main",
    "process",
]


# ============================================================================
# 1. 诊断模型与公共数据类
# ============================================================================

@dataclass(frozen=True)
class Diagnostic:
    """一条稳定的诊断信息（行列均从 1 开始）。"""

    code: str
    message: str
    file: str
    line: int
    column: int
    severity: str = "error"


class TranslationError(Exception):
    """翻译/分析/自检失败；可携带多条诊断。"""

    def __init__(self, diagnostics: Sequence[Diagnostic]):
        self.diagnostics: List[Diagnostic] = list(diagnostics)
        super().__init__("; ".join(
            f"{d.file}:{d.line}:{d.column}: [{d.code}] {d.message}"
            for d in self.diagnostics
        ))


@dataclass
class StepInfo:
    """一个挂起点（`_await` / `_await_static` / `_yield`）的计划信息。"""

    step: int
    kind: str                      # "await" | "await_static" | "yield"
    line: int
    column: int = 1
    callee: Optional[str] = None   # _yield 为 None
    receiver_name: Optional[str] = None
    receiver_var: Optional[str] = None
    receiver: Optional[str] = None       # receiver_name 的别名（便于测试/--explain）
    receiver_kind: Optional[str] = None   # None|"decl"|"assign_local"|"assign_expr"
    has_receiver: bool = False
    declares: bool = False
    callee_line: int = 0
    callee_column: int = 0


@dataclass
class CleanScopeInfo:
    """一个 `_scope { ... } _clean { ... }` 清理点的计划信息。"""

    id: int
    path: str
    label: str
    line: int
    column: int
    parent_id: int
    has_suspend: bool = False
    forced_promoted: List[str] = field(default_factory=list)


@dataclass
class FunctionPlan:
    """一个 async 函数的分析计划（供测试与 `--explain`）。"""

    name: str
    line: int
    return_type: str
    parameters: List[str]
    promoted: List[str]
    frame_fields: List[str]
    steps: List[StepInfo]
    suspension_count: int
    liveness_safe_locals: List[str]
    used_conservative_analysis: bool = True
    column: int = 1
    end_line: int = 0
    user_labels: List[str] = field(default_factory=list)
    address_escaped: List[str] = field(default_factory=list)
    all_locals: List[str] = field(default_factory=list)
    clean_scopes: List[CleanScopeInfo] = field(default_factory=list)


@dataclass
class TranslationResult:
    source_name: str
    functions: List[FunctionPlan]
    coro_source: Optional[str]
    header_source: Optional[str]
    generated: bool


# ============================================================================
# 2. 常量
# ============================================================================

ASYNC_KEYWORDS = ("_async", "_await", "_await_static", "_yield")
SUSPEND_KEYWORDS = ("_await", "_await_static", "_yield")
VAR_MARKERS = ("_var_local", "_var_frame")
CLEAN_KEYWORDS = ("_scope", "_clean")
CLEAN_FIELD = "ctx_clean_num"
CLEAN_HIGH_BIT = 0x8000
CLEAN_ID_MASK = 0x7FFF
MAX_CLEAN_SCOPES = 0x7FFF
POISON_MARKER = "CTX_CO_TRANSLATION_FAILED"
RESERVED_PREFIX = "_ctxgen_"
CORETVAL_NAME = "_coretval_"

# 生成模板/运行时直接拼写的标识符：源文件里的活动宏若与它们同名，会在生成 C 中
# 展开（连 `co->father`/`co->step` 这类成员名与 ctx_* API 调用也会被宏替换），
# 无法安全改名，统一 E3008 fail-closed。`NULL` 是标准宏（正常定义与生成代码兼容），
# `__ctx_customize_*` 是契约客制化宏，均不在此列。
TEMPLATE_MACRO_SENSITIVE = frozenset({
    # 模板形参
    "co", "father",
    # struct coro_stu 字段（生成代码实际访问）
    "son", "prv_data", "step", "something", "flag_is_paused",
    # 生成代码类型
    "coro_stu", "uint8_t",
    # 生成 wrapper/callback 调用的运行时 API
    "ctx_mem_alloc", "ctx_mem_data_alloc", "ctx_mem_free", "ctx_mem_data_free",
    "ctx_coro_init", "ctx_coro_wake",
    # 多核模板条件/临界区宏
    "_LTX_CRITICAL_INTO", "_LTX_CRITICAL_OUTO", "ltx_cfg_CORE_NUM",
    # clean/取消状态字段与保留关键字（_scope/_clean 宏形态保留在生成代码中）
    "ctx_clean_num", "_scope", "_clean",
})

C_KEYWORDS = frozenset({
    "auto", "break", "case", "char", "const", "continue", "default", "do",
    "double", "else", "enum", "extern", "float", "for", "goto", "if",
    "inline", "int", "long", "register", "restrict", "return", "short",
    "signed", "sizeof", "static", "struct", "switch", "typedef", "union",
    "unsigned", "void", "volatile", "while", "_Bool", "_Complex",
    "_Imaginary", "_Alignas", "_Alignof", "_Atomic", "_Generic", "_Noreturn",
    "_Static_assert", "_Thread_local",
    "_async", "_await", "_await_static", "_yield", "_var_local", "_var_frame",
})

FUNDAMENTAL_KEYWORDS = frozenset({
    "void", "char", "short", "int", "long", "float", "double", "signed",
    "unsigned", "_Bool", "_Complex",
})

TYPE_QUALIFIERS = frozenset({"const", "volatile", "restrict"})

# inline asm / GNU 扩展关键字（在 async 函数体内出现即明确报错）。
UNSUPPORTED_BODY_KEYWORDS = frozenset({
    "_Atomic", "_Generic", "_Pragma", "_Static_assert", "_Alignas", "_Alignof",
    "_Noreturn", "_Thread_local", "asm", "__asm", "__asm__", "typeof",
    "__typeof", "__typeof__", "__attribute__", "__attribute", "__declspec",
    "_Imaginary",
})

# 声明说明符里出现即报错（局部/返回/参数）的关键字。
_UNSUPPORTED_DECL_KEYWORDS = frozenset({
    "_Atomic", "_Alignas", "_Noreturn", "_Static_assert", "_Thread_local",
    "_Alignof", "_Generic", "_Pragma", "asm", "__asm", "__asm__",
    "typeof", "__typeof", "__typeof__", "__attribute__", "__attribute",
    "__declspec",
})

_DECL_START_KEYWORDS = frozenset({
    "auto", "char", "const", "double", "enum", "extern", "float", "for",
    "inline", "int", "long", "register", "restrict", "short", "signed",
    "static", "struct", "typedef", "union", "unsigned", "void", "volatile",
    "_Bool", "_Complex", "_Imaginary", "_Alignas", "_Atomic", "_Noreturn",
    "_Static_assert", "_Thread_local", "_var_local", "_var_frame",
})

_PUNCT_3 = (">>=", "<<=", "...")
_PUNCT_2 = (
    "->", "++", "--", "<<", ">>", "<=", ">=", "==", "!=", "&&", "||",
    "*=", "/=", "%=", "+=", "-=", "&=", "^=", "|=", "##",
)
_SINGLE_PUNCT = frozenset("[](){}.,;:?~!+-*/%^&|<>=#")

_ASSIGN_OPS = frozenset({
    "=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "^=", "|=",
})

_BINARY_ONLY_LEADING = frozenset({
    "/", "%", "<", ">", "<=", ">=", "==", "!=", "=", "+=", "-=", "*=",
    "/=", "%=", "<<=", ">>=", "&=", "^=", "|=", "?", ":", ",", "|", "^",
    "&&", "||", "##",
})

_OPERATOR_NEEDS_OPERAND = frozenset({
    "*", "/", "%", "+", "-", "<<", ">>", "<", ">", "<=", ">=", "==", "!=",
    "&", "^", "|", "&&", "||", "?", ":", ",", "=", "+=", "-=", "*=", "/=",
    "%=", "<<=", ">>=", "&=", "^=", "|=", "!", "~", "++", "--",
})

_OPERAND_START = frozenset({
    "(", "*", "&", "+", "-", "!", "~", "++", "--",
})

_TYPEISH_KEYWORDS = FUNDAMENTAL_KEYWORDS | TYPE_QUALIFIERS | frozenset({
    "struct", "union", "enum", "const", "volatile", "restrict", "signed",
    "unsigned", "short", "long",
})

# 合法的 C99 基础类型说明符组合（排序后比较）。
_VALID_FUNDAMENTAL = frozenset(tuple(sorted(x)) for x in (
    ("void",),
    ("char",),
    ("signed", "char"), ("unsigned", "char"),
    ("short",), ("short", "int"), ("signed", "short"),
    ("signed", "short", "int"), ("unsigned", "short"),
    ("unsigned", "short", "int"),
    ("int",), ("signed",), ("signed", "int"), ("unsigned",),
    ("unsigned", "int"),
    ("long",), ("long", "int"), ("signed", "long"), ("signed", "long", "int"),
    ("unsigned", "long"), ("unsigned", "long", "int"),
    ("long", "long"), ("long", "long", "int"), ("signed", "long", "long"),
    ("signed", "long", "long", "int"), ("unsigned", "long", "long"),
    ("unsigned", "long", "long", "int"),
    ("float",), ("double",), ("long", "double"),
    ("_Bool",),
    ("_Complex",), ("_Complex", "float"), ("_Complex", "double"),
    ("_Complex", "long", "double"),
))


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ("A" <= ch <= "Z") or ("a" <= ch <= "z")


def _is_ident_char(ch: str) -> bool:
    return ch == "_" or ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9")


# ============================================================================
# 3. 词法分析器
# ============================================================================

@dataclass(frozen=True)
class Token:
    kind: str        # IDENT / NUMBER / STRING / CHAR / PUNCT / PP
    text: str
    line: int        # 1-based
    column: int      # 1-based
    start: int       # 源字符串偏移（规范化后的源）
    end: int


class Lexer:
    """C99 词法器（token 级保留位置；跳过空白与注释；预处理指令为原子 token）。"""

    def __init__(self, source: str, filename: str):
        self.src = source
        self.filename = filename
        self.comments: List[Token] = []
        self.line_starts: List[int] = [0]
        for idx, ch in enumerate(source):
            if ch == "\n":
                self.line_starts.append(idx + 1)

    # -- 位置/错误 ---------------------------------------------------------
    def position(self, offset: int) -> Tuple[int, int]:
        idx = bisect.bisect_right(self.line_starts, offset) - 1
        if idx < 0:
            idx = 0
        return idx + 1, offset - self.line_starts[idx] + 1

    def _error(self, offset: int, message: str) -> None:
        line, col = self.position(offset)
        raise TranslationError([Diagnostic("E2001", message, self.filename, line, col)])

    # -- 字符串/字符常量 ---------------------------------------------------
    def _scan_quoted_text(self, quote_idx: int, quote: str, token_start: Optional[int] = None) -> int:
        src = self.src
        n = len(src)
        err_start = quote_idx if token_start is None else token_start
        j = quote_idx + 1
        while j < n:
            ch = src[j]
            if ch == quote:
                return j + 1
            if ch == "\n":
                self._error(err_start, "未闭合的字符串/字符常量（常量内出现未转义换行）")
            if ch == "\\":
                if j + 1 >= n:
                    self._error(err_start, "未闭合的字符串/字符常量")
                if src[j + 1] == "\n":
                    j += 2  # 行拼接：合法吞并
                    continue
                j += 2
                continue
            j += 1
        self._error(err_start, "未闭合的字符串/字符常量")

    # -- 主扫描 ------------------------------------------------------------
    def tokenize(self) -> List[Token]:
        src = self.src
        n = len(src)
        tokens: List[Token] = []

        def emit(kind: str, start: int, end: int) -> None:
            line, col = self.position(start)
            tokens.append(Token(kind, src[start:end], line, col, start, end))

        i = 0
        line_has_non_ws = False
        while i < n:
            ch = src[i]

            # 空白
            if ch in " \t\n\r\f\v":
                j = i
                while j < n and src[j] in " \t\n\r\f\v":
                    j += 1
                if "\n" in src[i:j]:
                    line_has_non_ws = False
                i = j
                continue

            # 行注释（含行尾 \ 续行吞并）
            if ch == "/" and i + 1 < n and src[i + 1] == "/":
                j = i + 2
                while j < n:
                    if src[j] == "\n":
                        break
                    if src[j] == "\\" and j + 1 < n and src[j + 1] == "\n":
                        j += 2
                        continue
                    j += 1
                cline, ccol = self.position(i)
                self.comments.append(Token("COMMENT", src[i:j], cline, ccol, i, j))
                i = j
                continue

            # 块注释
            if ch == "/" and i + 1 < n and src[i + 1] == "*":
                j = i + 2
                closed = False
                while j < n:
                    if src[j] == "*" and j + 1 < n and src[j + 1] == "/":
                        j += 2
                        closed = True
                        break
                    if src[j] == "\\" and j + 1 < n and src[j + 1] == "\n":
                        j += 2
                        continue
                    j += 1
                if not closed:
                    self._error(i, "未闭合的块注释")
                cline, ccol = self.position(i)
                self.comments.append(Token("COMMENT", src[i:j], cline, ccol, i, j))
                if "\n" in src[i:j]:
                    line_has_non_ws = False
                i = j
                continue

            # 预处理指令（行首第一个非空白/注释 token 为 #）
            if ch == "#" and not line_has_non_ws:
                j = i + 1
                while j < n:
                    c = src[j]
                    if c == "\\" and j + 1 < n and src[j + 1] == "\n":
                        j += 2
                        continue
                    if c == "\n":
                        break
                    if c in ('"', "'"):
                        j = self._scan_quoted_text(j, c)
                        continue
                    if c == "/" and j + 1 < n and src[j + 1] == "*":
                        k = j + 2
                        closed = False
                        while k < n:
                            if src[k] == "*" and k + 1 < n and src[k + 1] == "/":
                                k += 2
                                closed = True
                                break
                            if src[k] == "\\" and k + 1 < n and src[k + 1] == "\n":
                                k += 2
                                continue
                            k += 1
                        if not closed:
                            self._error(j, "未闭合的块注释")
                        j = k
                        continue
                    if c == "/" and j + 1 < n and src[j + 1] == "/":
                        j += 2
                        while j < n:
                            if src[j] == "\\" and j + 1 < n and src[j + 1] == "\n":
                                j += 2
                                continue
                            if src[j] == "\n":
                                break
                            j += 1
                        continue
                    j += 1
                emit("PP", i, j)
                if j < n and src[j] == "\n":
                    i = j + 1
                else:
                    i = j
                line_has_non_ws = False
                continue

            # 字符串/字符常量
            if ch == '"':
                end = self._scan_quoted_text(i, '"')
                emit("STRING", i, end)
                i = end
                line_has_non_ws = True
                continue
            if ch == "'":
                end = self._scan_quoted_text(i, "'")
                emit("CHAR", i, end)
                i = end
                line_has_non_ws = True
                continue

            # pp-number（C99 6.4.8）
            if ("0" <= ch <= "9") or (ch == "." and i + 1 < n and "0" <= src[i + 1] <= "9"):
                j = i + 1
                while j < n:
                    c = src[j]
                    if _is_ident_char(c) or c == ".":
                        j += 1
                        continue
                    if c in "+-" and src[j - 1] in "eEpP":
                        j += 1
                        continue
                    break
                emit("NUMBER", i, j)
                i = j
                line_has_non_ws = True
                continue

            # 标识符 / 带前缀的字符串或字符常量
            if _is_ident_start(ch):
                j = i + 1
                while j < n and _is_ident_char(src[j]):
                    j += 1
                word = src[i:j]
                if word in ("L", "u", "U", "u8") and j < n and src[j] in ('"', "'"):
                    if word == "u8" and src[j] == "'":
                        self._error(i, "不支持 u8 字符常量前缀")
                    end = self._scan_quoted_text(j, src[j], token_start=i)
                    emit("STRING" if src[j] == '"' else "CHAR", i, end)
                    i = end
                    line_has_non_ws = True
                    continue
                emit("IDENT", i, j)
                i = j
                line_has_non_ws = True
                continue

            # 标点（多字符运算符优先）
            matched: Optional[str] = None
            for p in _PUNCT_3:
                if src.startswith(p, i):
                    matched = p
                    break
            if matched is None:
                for p in _PUNCT_2:
                    if src.startswith(p, i):
                        matched = p
                        break
            if matched is None and ch in _SINGLE_PUNCT:
                matched = ch
            if matched is not None:
                emit("PUNCT", i, i + len(matched))
                i += len(matched)
                line_has_non_ws = True
                continue

            # 反斜杠续行：普通代码中不支持（fail-closed）
            if ch == "\\" and i + 1 < n and src[i + 1] == "\n":
                self._error(
                    i,
                    "普通代码中不支持反斜杠续行；续行仅支持出现在预处理指令、字符串/字符常量或注释中",
                )
            self._error(i, "非法的源字符：{!r}".format(ch))

        return tokens


def normalize_source_text(source: str) -> str:
    """去掉开头 BOM，并把 CRLF/CR 统一为 LF（行号按规范化后的物理行计）。"""

    if source.startswith("\ufeff"):
        source = source[1:]
    return source.replace("\r\n", "\n").replace("\r", "\n")


# ============================================================================
# 4. 源字符/标识符扫描小工具（预处理指令内容、保留名检查）
# ============================================================================

def scan_pp_identifiers(text: str) -> List[str]:
    """从预处理指令文本中提取（字符串/字符/注释之外的）标识符。"""

    result: List[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
            continue
        if ch == '"' or ch == "'":
            quote = ch
            i += 1
            while i < n:
                if text[i] == quote:
                    i += 1
                    break
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n:
                if text[i] == "\\" and i + 1 < n and text[i + 1] == "\n":
                    i += 2
                    continue
                if text[i] == "\n":
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if _is_ident_start(ch):
            j = i + 1
            while j < n and _is_ident_char(text[j]):
                j += 1
            result.append(text[i:j])
            i = j
            continue
        i += 1
    return result


def pp_directive_keyword(text: str) -> Optional[str]:
    """提取 `#  if` 这类指令的名字（跳过空白与注释）。"""

    n = len(text)
    i = 0
    # 跳过行首空白到 '#'
    while i < n and text[i] in " \t\f\v":
        i += 1
    if i >= n or text[i] != "#":
        return None
    i += 1
    while i < n:
        ch = text[i]
        if ch in " \t\f\v\r\n":
            i += 1
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            if j < 0:
                return None
            i = j + 2
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            return None
        break
    if i >= n or not _is_ident_start(text[i]):
        return None
    j = i + 1
    while j < n and _is_ident_char(text[j]):
        j += 1
    return text[i:j]


# ============================================================================
# 5. 路径、输入输出与原子写入
# ============================================================================

_UNSAFE_BASENAME_CHARS = set('"\\\n\r\u2028\u2029')


def _basename_is_unsafe(name: str) -> Optional[str]:
    if not name or name in (".", ".."):
        return "文件名为空或非法"
    for ch in name:
        code = ord(ch)
        if ch in _UNSAFE_BASENAME_CHARS:
            return "文件名含引号/反斜杠/换行等无法安全放入 #include/#line 的字符"
        if code < 0x20 or 0x7F <= code <= 0x9F:
            return "文件名含控制字符，无法安全放入 #include/#line"
    return None


def output_paths(input_path) -> Tuple[Path, Path]:
    """按旧契约计算 `.c.coro` 与 `.c.coro.h` 输出路径。"""

    text = os.fspath(input_path)
    base = os.path.splitext(text)[0]
    return Path(base + ".c.coro"), Path(base + ".c.coro.h")


def _read_text_file(path, *, what: str = "文件") -> str:
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise TranslationError([Diagnostic(
            "E1001", f"无法读取{what} {p}: {exc}", str(p), 1, 1,
        )])
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        prefix = data[:exc.start]
        line = prefix.count(b"\n") + 1
        last_nl = prefix.rfind(b"\n")
        col = exc.start - last_nl
        raise TranslationError([Diagnostic(
            "E1001",
            f"{what}不是合法 UTF-8: {exc.reason}（字节偏移 {exc.start}）",
            str(p), line, col,
        )])


def read_path_list(list_path) -> List[Path]:
    """按 coro_build/coro_list 契约读取 -L 列表（去重且保持顺序）。"""

    lp = Path(list_path)
    text = _read_text_file(lp, what="列表文件")
    base_dir = lp.resolve().parent
    result: List[Path] = []
    seen: Set[str] = set()
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if len(line) >= 2 and line[0] == line[-1] and line[0] in ('"', "'"):
            line = line[1:-1]
        if not line:
            raise TranslationError([Diagnostic(
                "E1001", "列表中的路径为空", str(lp), lineno, 1,
            )])
        p = Path(line)
        if not p.is_absolute():
            p = base_dir / p
        p = Path(os.path.normpath(str(p)))
        if not p.is_file():
            raise TranslationError([Diagnostic(
                "E1001", f"列表中的源文件不存在或不是普通文件: {p}", str(lp), lineno, 1,
            )])
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in seen:
            continue
        seen.add(key)
        result.append(p)
    return result


def validate_basename_for_output(source) -> None:
    """检查源文件 basename 可安全用于 #include/#line；不合法时报 E1001。"""

    p = Path(source)
    name = p.name
    reason = _basename_is_unsafe(name)
    if reason is not None:
        raise TranslationError([Diagnostic(
            "E1001", f"{reason}: {name!r}", str(p), 1, 1,
        )])


def _conflict_diag(source: Path, message: str) -> Diagnostic:
    return Diagnostic("E1001", message, str(source), 1, 1)


def check_output_conflicts(sources: Sequence[Path], *, list_path: Optional[Path] = None) -> None:
    """检查不安全 basename 及输出路径冲突（normcase(abspath)），冲突报 E1001。"""

    diags: List[Diagnostic] = []
    seen_inputs: Set[str] = set()
    deduped: List[Path] = []
    for src in sources:
        key = os.path.normcase(os.path.abspath(str(src)))
        if key in seen_inputs:
            continue
        seen_inputs.add(key)
        deduped.append(src)

    input_keys: Dict[str, Path] = {}
    output_keys: Dict[str, Tuple[Path, Path]] = {}
    list_key = os.path.normcase(os.path.abspath(str(list_path))) if list_path is not None else None

    for src in deduped:
        if src.name.endswith(".coro") or src.name.endswith(".coro.h"):
            diags.append(_conflict_diag(
                src,
                f"输入文件 {src} 本身是翻译产物（.coro/.coro.h）或与输出命名冲突；拒绝覆盖，请传入原始 .c 文件",
            ))
            continue
        try:
            validate_basename_for_output(src)
        except TranslationError as exc:
            diags.extend(exc.diagnostics)
            continue
        in_key = os.path.normcase(os.path.abspath(str(src)))
        input_keys[in_key] = src
        coro, header = output_paths(src)
        for out in (coro, header):
            out_key = os.path.normcase(os.path.abspath(str(out)))
            if out_key in output_keys:
                other_src, other_out = output_keys[out_key]
                if os.path.normcase(os.path.abspath(str(other_src))) != in_key:
                    diags.append(_conflict_diag(
                        src,
                        f"输出路径冲突：{src} 与 {other_src} 都映射到 {out}（按 normcase(abspath) 比较）",
                    ))
                continue
            output_keys[out_key] = (src, out)

    for out_key, (src, out) in output_keys.items():
        if out_key in input_keys:
            diags.append(_conflict_diag(
                src, f"输出路径与输入文件冲突：{out} 同时是输入文件 {input_keys[out_key]}",
            ))
        if list_key is not None and out_key == list_key:
            diags.append(_conflict_diag(
                src, f"输出路径与 -L 列表文件冲突：{out}",
            ))

    if diags:
        raise TranslationError(diags)


@dataclass
class _FileTranslation:
    source: Path
    result: TranslationResult


def _poison_normalize_text(text: object) -> str:
    """把任意文本压成单行可打印文本（换行/控制字符→空格，空白折叠，拆开 `??`）。

    C0/C1 控制字符（0x00–0x1F、0x7F、0x80–0x9F）、U+2028/U+2029、BOM/非字符
    U+FEFF/U+FFFE/U+FFFF 及 lone surrogate（U+D800–U+DFFF）都替换为空格，保证输出
    可安全 UTF-8 编码、不会把不可见/代理字符带入 C 源；Windows 路径反斜杠保留。
    """

    s = str(text)
    s = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    out: List[str] = []
    for ch in s:
        o = ord(ch)
        if (
            o < 0x20
            or o == 0x7F
            or 0x80 <= o <= 0x9F
            or 0xD800 <= o <= 0xDFFF
            or ch in ("\u2028", "\u2029", "\ufeff", "\ufffe", "\uffff")
        ):
            out.append(" ")
        else:
            out.append(ch)
    s = "".join(out)
    # 拆开连续 '?'：防止 C 编译器（尤其 -trigraphs/旧嵌入式编译器）把 ??/ 等
    # 当作 trigraph（??/ → 反斜杠，行尾会拼接下一物理行）。
    s = re.sub(r"\?{2,}", lambda m: " ".join(m.group(0)), s)
    return re.sub(r"[ \t\f\v]+", " ", s).strip()


def _neutralize_comment_tokens(text: str) -> str:
    """反复拆开 `/*`、`*/`、`//`，直到没有残留（防止重叠序列如 `///`、`*/*`）。

    每次替换都会插入一个空格，实测所有 `/*\\?` 长度 ≤8 组合至多 2 轮收敛；仍设 64 轮
    上限，超限时采用 fail-safe：在每个 `*`、`/` 后插入空格，彻底拆散任何残留分隔符。
    """

    s = text
    for _ in range(64):
        new = s.replace("*/", "* /").replace("/*", "/ *").replace("//", "/ /")
        if new == s:
            return new
        s = new
    return "".join(ch + (" " if ch in "*/" else "") for ch in s)


def _poison_comment_line(text: object) -> str:
    """用于块注释单行内容的净化：中和 */ 与 /*；行尾反斜杠改为 `_` 防续行。

    引号/双引号在块注释中是普通字符，保留原文；`??` 已在 `_poison_normalize_text`
    拆开，不会形成 trigraph 续行。行尾反斜杠若保留会在翻译阶段 2 与下一物理行拼接
    （即使中间有空格，GCC `-Werror` 也会报 `backslash and newline separated by space`），
    因此统一替换为等长 `_`（不用 `/`，避免与前一字符 `*`/`/` 组成 `*/`/`//`）。
    """

    s = _poison_normalize_text(text)
    s = _neutralize_comment_tokens(s)
    if s.endswith("\\"):
        s = re.sub(r"\\+$", lambda m: "_" * len(m.group(0)), s)
    return s


_POISON_COMMENT_WIDTH = 1000


def _poison_wrap_comment(
    prefix: str,
    text: object,
    *,
    cont_prefix: str = " *   ",
    width: int = _POISON_COMMENT_WIDTH,
) -> List[str]:
    """把一条注释内容净化并按 `width` 折行，返回完整的块注释行（含前缀）。

    * 先经 `_poison_comment_line` 净化：中和 `*/`/`/*`、换行/控制字符、行尾反斜杠；
    * 优先在空格处折行，断点空格保留在上一行行尾，因此按前缀剥除后拼接即可无损还原
      完整诊断文本；超长 token（如 50KB 单行诊断/超长路径）硬切，不丢字符；
    * 续行均使用以 `" *"` 开头的 `cont_prefix`，始终位于块注释内且不会产生新的 `*/`；
    * 每行含前缀总长度 ≤ `width`；若某行（最后一个词/硬切）以反斜杠结尾，则把行尾
      连续反斜杠替换为等长 `_`（不用 `/`，避免与行尾 `*`/`/` 组成 `*/`、`//`），
      防止反斜杠续行或 GCC 严格告警。
    """

    if not prefix.startswith(" *") or not cont_prefix.startswith(" *"):
        raise ValueError("poison comment prefixes must stay inside a block comment")
    s = _poison_comment_line(text)
    if not s:
        return [prefix.rstrip()]
    words = s.split(" ")
    out: List[str] = []
    cur_prefix = prefix
    cur = prefix
    has_content = False

    def flush(line: str) -> None:
        # 行尾反斜杠（即使后面还有断行保留的空格）都替换为 `_`，防止 C 行拼接或
        # GCC `backslash and newline separated by space` 告警。
        if re.search(r"\\+[ \t]*$", line):
            line = re.sub(r"\\+(?=[ \t]*$)", lambda m: "_" * len(m.group(0)), line)
        out.append(line)

    for word in words:
        sep = " " if has_content else ""
        if len(cur) + len(sep) + len(word) <= width:
            cur += sep + word
            has_content = True
            continue
        if has_content:
            # 在该词前断行；把分隔空格留在上一行行尾，保证完整文本可无损还原。
            flush(cur + (" " if len(cur) < width else ""))
            cur_prefix = cont_prefix
            cur = cont_prefix
            has_content = False
        remaining = word
        while remaining:
            capacity = width - len(cur_prefix)
            if not has_content:
                cut = max(1, capacity)
                if len(remaining) <= cut:
                    cur = cur_prefix + remaining
                    has_content = True
                    remaining = ""
                    break
                while cut > 1 and remaining[cut - 1] == "\\":
                    cut -= 1
                chunk = remaining[:cut]
                remaining = remaining[cut:]
                flush(cur_prefix + chunk)
                # 首个物理行用首行前缀（如 " * Source file: "），后续硬切续行改用
                # cont_prefix，避免每行重复字段标签。
                cur_prefix = cont_prefix
                cur = cur_prefix
                has_content = False
            else:
                # 当前行已有内容（仅当单词可完整放入才会走到这里）。
                cur += " " + remaining
                has_content = True
                remaining = ""
    if has_content:
        flush(cur)
    return out


def _poison_error_line(text: object, max_len: int = 800) -> str:
    """用于 `#error` 单行消息的净化：中和注释/引号/控制字符并限制长度。

    单引号与双引号都替换为空格并重新折叠空白（不再产生任一引号字符），避免路径或诊断
    中的不配对 `'` 让 GCC/Keil/IAR 先报 `missing terminating ' character` / 词法错误；
    `/*`、`*/`、`//` 均被拆开，`??` 已由 normalize 拆开，换行/控制字符压成空格，
    行尾连续反斜杠替换为等长 `_`（补空格仍会触发 GCC `backslash and newline separated
    by space` 告警，替换为 `/` 又可能与行尾 `*`/`/` 组成 `*/`/`//`，故用 `_`）；替换后
    再做一次循环净化，保证结果不含 `'`、`"`、`/*`、`*/`、`//`、换行且不以反斜杠结尾，
    单行 ≤ `max_len`（调用方再加 `#error ` 前缀）。
    """

    s = _poison_normalize_text(text)
    s = s.replace("'", " ").replace('"', " ")
    s = _neutralize_comment_tokens(s)
    s = re.sub(r"[ \t]+", " ", s).strip()
    if len(s) > max_len:
        s = s[:max_len - 3].rstrip() + "..."
    if s.endswith("\\"):
        s = re.sub(r"\\+$", lambda m: "_" * len(m.group(0)), s)
    s = _neutralize_comment_tokens(s)
    return s


def _render_poison_output(
    source: Path,
    kind: str,
    diagnostics: Sequence[Diagnostic],
) -> str:
    """生成确定性的毒化输出（.coro / .coro.h）：marker 首行 + 完整诊断注释 + #error。

    两个输出独立生成、互不 include，避免同一失败被重复报两条 #error。内容不含时间戳，
    统一 LF/UTF-8；源路径/诊断中的注释终止符、换行/控制字符、行尾反斜杠与 trigraph 均被
    中和。注释按 ≤1000 列折行（保留全部诊断/路径字符，超长 token 硬切），#error 为单行
    ≤约 807 字符且不含任一引号字符与注释起始符，确保毒化文件是合法 C 且在 #error 处失败。
    """

    target = ".coro.h" if kind == "header" else ".coro"
    safe_diags: List[Diagnostic] = list(diagnostics)
    if not safe_diags:
        safe_diags = [Diagnostic("E4001", "翻译失败（未提供诊断）", str(source), 1, 1)]
    lines: List[str] = [
        f"/* {POISON_MARKER}: translation failed; previous output has been replaced; DO NOT COMPILE.",
        " *",
        f" * Poisoned output target: {target}",
    ]
    # 超长源路径/诊断全部折行，避免 50KB 单行注释超出 C99 逻辑行下限或嵌入式编译器限制。
    lines.extend(_poison_wrap_comment(" * Source file: ", source, cont_prefix=" *   "))
    lines.extend([
        f" * Translation failed with {len(safe_diags)} diagnostic(s); the old generated output is no longer valid.",
        " * Diagnostics (code, file:line:column, message):",
    ])
    for idx, d in enumerate(safe_diags, 1):
        code = _poison_comment_line(d.code)
        loc = _poison_comment_line(f"{d.file}:{d.line}:{d.column}")
        msg = _poison_comment_line(d.message)
        lines.extend(_poison_wrap_comment(
            " *   ",
            f"[{idx}] [{code}] {loc}: {msg}",
            cont_prefix=" *     ",
        ))
    if len(safe_diags) > 1:
        lines.append(
            f" * Primary diagnostic is repeated in the #error line; "
            f"{len(safe_diags) - 1} additional diagnostic(s) are listed above."
        )
    lines.append(" * Fix the source file and run the translator again; this poisoned output will be replaced.")
    lines.append(" */")
    primary = safe_diags[0]
    primary_loc = f"{primary.file}:{primary.line}:{primary.column}"
    error_body = _poison_error_line(
        f"{POISON_MARKER}: {primary.code} {primary_loc}: {primary.message}"
    )
    lines.append(f"#error {error_body}")
    return "\n".join(lines) + "\n"


def _should_poison_diagnostics(diags: Sequence[Diagnostic]) -> bool:
    """翻译阶段错误是否应写入毒化输出：E2xxx/E3xxx/E4xxx 毒化；E1xxx（读取/IO/冲突）不毒化。"""

    return bool(diags) and all(not d.code.startswith("E1") for d in diags)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _atomic_write_temp(target: Path, content: str) -> Path:
    """在 target 同目录写一个临时文件；不替换 target。"""

    parent = target.parent
    if not parent.exists():
        raise OSError(f"输出目录不存在: {parent}")
    fd, tmp_name = tempfile.mkstemp(prefix="." + target.name + ".", suffix=".tmp", dir=str(parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        _unlink_quiet(tmp)
        raise
    return tmp


def _restore_bytes(path: Path, old: Optional[bytes]) -> None:
    if old is None:
        _unlink_quiet(path)
        return
    try:
        parent = path.parent
        fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".rollback.", suffix=".tmp", dir=str(parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(old)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except Exception:
            _unlink_quiet(tmp)
            raise
    except OSError:
        pass


def commit_results(
    translations: Sequence[_FileTranslation],
    *,
    check: bool,
    poisoned: Sequence[Tuple[Path, Sequence[Diagnostic]]] = (),
) -> None:
    """批量原子提交：成功输出 + 陈旧清理 + 失败毒化输出作为同一事务。

    `poisoned` 为 (源路径, 诊断列表)，每项把 `.coro` 与 `.coro.h` 原子替换为毒化内容；
    提交 I/O 失败时整体回滚，并在 E1001 之前保留原始翻译诊断。`check=True` 时绝不写/删。
    """

    if check:
        return

    writes: List[Tuple[Path, str]] = []
    deletes: List[Path] = []
    poison_diags: List[Diagnostic] = []
    for item in translations:
        coro, header = output_paths(item.source)
        if item.result.generated:
            assert item.result.coro_source is not None and item.result.header_source is not None
            writes.append((coro, item.result.coro_source))
            writes.append((header, item.result.header_source))
        else:
            for stale in (coro, header):
                if stale.exists():
                    deletes.append(stale)

    for source, diags in poisoned:
        coro, header = output_paths(source)
        writes.append((coro, _render_poison_output(source, "coro", diags)))
        writes.append((header, _render_poison_output(source, "header", diags)))
        poison_diags.extend(diags)

    if not writes and not deletes:
        return

    def fail_e1001(message: str, exc: OSError) -> TranslationError:
        return TranslationError([
            *poison_diags,
            Diagnostic(
                "E1001", message, str(exc.filename or ""), 1, 1,
            ),
        ])

    # 1) 快照旧内容（用于提交失败回滚）
    snapshot: Dict[Path, Optional[bytes]] = {}
    try:
        for target, _content in writes:
            if target.exists():
                snapshot[target] = target.read_bytes()
            else:
                snapshot[target] = None
        for target in deletes:
            if target.exists():
                snapshot[target] = target.read_bytes()
    except OSError as exc:
        raise fail_e1001(f"读取已有输出以准备原子替换失败: {exc}", exc)

    # 2) 准备全部临时文件
    prepared: List[Tuple[Path, Path]] = []
    try:
        for target, content in writes:
            tmp = _atomic_write_temp(target, content)
            prepared.append((tmp, target))
    except OSError as exc:
        for tmp, _target in prepared:
            _unlink_quiet(tmp)
        raise fail_e1001(f"写入临时输出文件失败: {exc}", exc)

    # 3) 提交（替换 + 删除陈旧输出）；失败则回滚
    touched: List[Path] = []
    try:
        for tmp, target in prepared:
            os.replace(tmp, target)
            touched.append(target)
        for stale in deletes:
            stale.unlink()
            touched.append(stale)
    except OSError as exc:
        for tmp, _target in prepared:
            if tmp.exists():
                _unlink_quiet(tmp)
        for target in reversed(touched):
            _restore_bytes(target, snapshot.get(target))
        raise fail_e1001(f"原子替换输出失败（已尝试回滚）: {exc}", exc)


# ============================================================================
# 6. 类型/声明/变量/AST 数据模型
# ============================================================================

@dataclass
class SpecItem:
    kind: str                 # 'qualifier' | 'fundamental' | 'tag' | 'typedef' | 'storage' | 'marker'
    words: List[str]
    token: Token


@dataclass
class DeclSpecs:
    items: List[SpecItem]
    storage: Optional[str] = None     # 'static' | 'extern' | 'auto' | 'register' | None
    marker: Optional[str] = None      # '_var_local' | '_var_frame' | None
    is_inline: bool = False

    def has_type(self) -> bool:
        return any(it.kind in ("fundamental", "tag", "typedef") for it in self.items)

    def fundamental_words(self) -> List[str]:
        words: List[str] = []
        for it in self.items:
            if it.kind == "fundamental":
                words.extend(it.words)
        return words

    def tag_words(self) -> List[str]:
        for it in self.items:
            if it.kind == "tag":
                return list(it.words)
        return []

    def typedef_words(self) -> List[str]:
        for it in self.items:
            if it.kind == "typedef":
                return list(it.words)
        return []

    def base_words(
        self,
        *,
        include_storage: bool,
        include_inline: bool = False,
        drop_const: bool = False,
        drop_restrict: bool = False,
        drop_markers: bool = True,
    ) -> List[str]:
        words: List[str] = []
        for it in self.items:
            if it.kind == "marker":
                if not drop_markers:
                    words.extend(it.words)
                continue
            if it.kind == "storage":
                if include_storage:
                    words.extend(it.words)
                continue
            if it.kind == "inline":
                if include_inline:
                    words.extend(it.words)
                continue
            if it.kind == "qualifier":
                q = it.words[0]
                if q == "const" and drop_const:
                    continue
                if q == "restrict" and drop_restrict:
                    continue
                words.extend(it.words)
                continue
            if it.kind in ("fundamental", "tag", "typedef"):
                words.extend(it.words)
                continue
            words.extend(it.words)
        return words


@dataclass
class PointerLevel:
    qualifiers: List[str]
    tokens: List[Token]


@dataclass
class ArraySuffix:
    dim_tokens: List[Token]
    open_tok: Token
    close_tok: Token
    is_empty: bool


@dataclass
class Initializer:
    kind: str                  # 'expr' | 'brace' | 'await'
    tokens: List[Token]
    await_call: Optional["AwaitCall"] = None


@dataclass
class Declarator:
    name: str
    name_token: Token
    pointer_levels: List[PointerLevel]
    arrays: List[ArraySuffix]
    initializer: Optional[Initializer] = None

    def is_array(self) -> bool:
        return bool(self.arrays)


@dataclass
class AwaitCall:
    kind: str                  # 'await' | 'await_static' | 'yield'
    tok: Token
    callee: Optional[str]
    callee_tok: Optional[Token]
    obj_tokens: List[Token]
    args_tokens: List[Token]
    end_tok: Token


@dataclass
class VarInfo:
    name: str
    token: Token
    specs: Optional[DeclSpecs]
    declarator: Optional[Declarator]
    is_param: bool
    storage: str               # 'auto' | 'static' | 'extern'
    marker: Optional[str]
    is_array: bool
    is_void: bool
    scope_start: int
    scope_end: int = 0
    for_group: Optional["ForGroup"] = None
    address_taken: bool = False
    promoted: bool = False
    self_await_ref: bool = False
    declared_scope_depth: int = 0

    @property
    def is_frame(self) -> bool:
        return self.is_param or self.promoted


@dataclass
class ForGroup:
    token: Token
    vars: List[VarInfo] = field(default_factory=list)
    has_suspend: bool = False
    must_promote: bool = False


# -- AST 节点 -----------------------------------------------------------------

@dataclass
class Label:
    tok: Token
    line: int = 0

    def __post_init__(self) -> None:
        self.line = self.tok.line


@dataclass
class CaseLabel(Label):
    value_tokens: List[Token] = field(default_factory=list)
    is_default: bool = False
    switch_id: int = 0


@dataclass
class UserLabel(Label):
    name: str = ""


@dataclass
class Block:
    stmts: List["Stmt"]
    lbrace: Token
    rbrace: Token


@dataclass
class EmptyStmt:
    tok: Token


@dataclass
class ExprStmt:
    tokens: List[Token]
    semi: Token


@dataclass
class DeclStmt:
    specs: DeclSpecs
    declarators: List[Declarator]
    vars: List[VarInfo]
    first_tok: Token
    semi: Token
    is_for_init: bool = False


@dataclass
class AwaitStmt:
    call: AwaitCall
    step: int
    step_info: StepInfo


@dataclass
class YieldStmt:
    call: AwaitCall
    step: int
    step_info: StepInfo


@dataclass
class AssignAwaitStmt:
    lhs_tokens: List[Token]
    call: AwaitCall
    step: int
    step_info: StepInfo
    receiver_var: Optional[VarInfo] = None
    receiver_kind: str = "assign_expr"


@dataclass
class DeclAwaitStmt:
    specs: DeclSpecs
    declarator: Declarator
    var: VarInfo
    call: AwaitCall
    step: int
    step_info: StepInfo


@dataclass
class IfStmt:
    tok: Token
    cond_tokens: List[Token]
    then_stmt: "Stmt"
    else_stmt: Optional["Stmt"] = None


@dataclass
class WhileStmt:
    tok: Token
    cond_tokens: List[Token]
    body: "Stmt"


@dataclass
class DoWhileStmt:
    tok: Token
    body: "Stmt"
    cond_tokens: List[Token]


@dataclass
class ForStmt:
    tok: Token
    init: Optional[object]          # DeclStmt | ExprStmt | None
    cond_tokens: Optional[List[Token]]
    iter_tokens: Optional[List[Token]]
    body: "Stmt"
    for_group: Optional[ForGroup] = None


@dataclass
class SwitchStmt:
    tok: Token
    expr_tokens: List[Token]
    body: "Stmt"
    switch_id: int


@dataclass
class LabeledStmt:
    labels: List[Label]
    stmt: "Stmt"


@dataclass
class BreakStmt:
    tok: Token


@dataclass
class ContinueStmt:
    tok: Token


@dataclass
class GotoStmt:
    tok: Token
    label_tok: Token


@dataclass
class ReturnStmt:
    tok: Token
    expr_tokens: Optional[List[Token]]
    semi: Token


@dataclass
class ScopeCleanStmt:
    scope_tok: Token
    body: Block
    clean_tok: Token
    clean_body: Block
    scope: CleanScopeInfo


Stmt = object  # 文档性别名；实际使用上面的 dataclass。

# __all__ 之外、CLI 仍然需要的入口名
__all__ += ["TranslationError", "Diagnostic", "StepInfo", "FunctionPlan",
            "TranslationResult", "translate_source", "translate_file",
            "output_paths", "main", "process"]


# ============================================================================
# 7. 声明渲染与解析辅助
# ============================================================================

def _make_error(
    filename: str,
    code: str,
    message: str,
    tok: Optional[Token] = None,
    *,
    line: Optional[int] = None,
    column: Optional[int] = None,
) -> TranslationError:
    if tok is not None:
        line, column = tok.line, tok.column
    return TranslationError([Diagnostic(
        code, message, filename,
        line if line is not None else 1,
        column if column is not None else 1,
    )])


def _pointer_text(
    levels: Sequence[PointerLevel],
    *,
    drop_restrict: bool = False,
    drop_outer_const: bool = False,
) -> str:
    parts: List[str] = []
    count = len(levels)
    for idx, level in enumerate(levels):
        quals: List[str] = []
        for q in level.qualifiers:
            if q == "restrict" and drop_restrict:
                continue
            if q == "const" and drop_outer_const and idx == count - 1:
                continue
            quals.append(q)
        if quals:
            parts.append("* " + " ".join(quals))
        else:
            parts.append("*")
    return " ".join(parts)


def _arrays_text(decl: Declarator) -> str:
    out: List[str] = []
    for arr in decl.arrays:
        inner = " ".join(t.text for t in arr.dim_tokens)
        out.append("[" + inner + "]")
    return "".join(out)


def _field_type_text(specs: DeclSpecs, decl: Declarator) -> str:
    base = " ".join(specs.base_words(
        include_storage=False,
        include_inline=False,
        drop_const=(len(decl.pointer_levels) == 0),
        drop_restrict=True,
        drop_markers=True,
    ))
    ptr = _pointer_text(decl.pointer_levels, drop_restrict=True, drop_outer_const=True)
    return (base + (" " + ptr if ptr else "")).strip()


def _field_decl_text(specs: DeclSpecs, decl: Declarator) -> str:
    typ = _field_type_text(specs, decl)
    return f"{typ} {decl.name}{_arrays_text(decl)}".strip()


def _local_type_text(specs: DeclSpecs) -> str:
    return " ".join(specs.base_words(
        include_storage=True, include_inline=False, drop_markers=True,
    )).strip()


def _local_decl_text(specs: DeclSpecs, decl: Declarator) -> str:
    base = _local_type_text(specs)
    ptr = _pointer_text(decl.pointer_levels)
    decl_part = (ptr + " " if ptr else "") + decl.name + _arrays_text(decl)
    return f"{base} {decl_part}".strip()


def _param_decl_text(specs: DeclSpecs, decl: Declarator) -> str:
    base = " ".join(specs.base_words(
        include_storage=False, include_inline=False, drop_markers=True,
    )).strip()
    ptr = _pointer_text(decl.pointer_levels)
    decl_part = (ptr + " " if ptr else "") + decl.name
    return f"{base} {decl_part}".strip()


def _return_type_text(specs: DeclSpecs, ptrs: Sequence[PointerLevel]) -> str:
    base = " ".join(specs.base_words(
        include_storage=False, include_inline=False, drop_markers=True,
    )).strip()
    ptr = _pointer_text(ptrs)
    return (base + (" " + ptr if ptr else "")).strip()


def _retval_type_text(specs: DeclSpecs, ptrs: Sequence[PointerLevel], is_void: bool) -> str:
    if is_void and not ptrs:
        return "int"
    base = " ".join(specs.base_words(
        include_storage=False,
        include_inline=False,
        drop_const=(len(ptrs) == 0),
        drop_restrict=True,
        drop_markers=True,
    )).strip()
    ptr = _pointer_text(ptrs, drop_restrict=True, drop_outer_const=True)
    return (base + (" " + ptr if ptr else "")).strip()


@dataclass
class ParamDecl:
    specs: DeclSpecs
    declarator: Declarator


@dataclass
class FunctionHeader:
    name: str
    name_tok: Token
    async_tok: Token
    return_specs: DeclSpecs
    return_pointer_levels: List[PointerLevel]
    return_type_text: str
    retval_type_text: str
    is_void_return: bool
    params: List[ParamDecl]
    storage: Optional[str]          # 'static' | 'extern' | None（来自返回说明符）
    is_inline: bool
    lbrace: Token
    rbrace: Token
    end_line: int


@dataclass
class ParsedFunction:
    header: FunctionHeader
    body: Block
    parser: "FunctionParser"
    start_index: int
    end_index: int


class FunctionParser:
    """解析一个 `_async` 函数定义：签名、语句 AST、作用域/名称解析与挂起点。"""

    def __init__(
        self,
        tokens: Sequence[Token],
        source: str,
        filename: str,
        start_idx: int,
        typedef_names: Optional[Set[str]] = None,
    ):
        self.tokens = list(tokens)
        self.source = source
        self.filename = filename
        self.start_idx = start_idx
        self.pos = start_idx
        self.n = len(self.tokens)
        self.typedef_names: Set[str] = set(typedef_names or ())

        self.scopes: List[Dict[str, VarInfo]] = []
        self.scope_kinds: List[str] = []
        self.all_declared_names: Set[str] = set()
        self.params: List[VarInfo] = []
        self.locals_order: List[VarInfo] = []
        self.resolve_map: Dict[int, VarInfo] = {}
        self.steps: List[StepInfo] = []
        self.next_step = 0
        self.suspend_count = 0
        self.suspend_tokens: List[Token] = []
        self.user_labels_seen: Dict[str, Token] = {}
        self.user_labels_order: List[str] = []
        self.goto_refs: List[Tuple[str, Token]] = []
        self.switch_stack: List[int] = []
        self.next_switch_id = 0
        self.breakable_depth = 0
        self.loop_depth = 0
        self.has_user_return = False
        self.case_labels: List[CaseLabel] = []
        self.end_tok: Optional[Token] = None
        # `_scope`/`_clean` 解析状态（task-16）
        self.clean_scopes: List[CleanScopeInfo] = []
        self.clean_stack: List[CleanScopeInfo] = []
        self.clean_child_counts: Dict[int, int] = {}
        self.clean_ranges: Dict[int, Tuple[int, int]] = {}
        self.next_clean_id = 0
        self.in_clean = 0
        self.switch_clean_stack: List[int] = []
        self.label_scope_stack: Dict[str, Tuple[int, ...]] = {}
        self.goto_scope_stacks: List[Tuple[str, Token, Tuple[int, ...]]] = []

        self.header: Optional[FunctionHeader] = None
        self.body: Optional[Block] = None

    # -- 基础工具 ----------------------------------------------------------
    def _err(self, code: str, message: str, tok: Optional[Token] = None,
             **kw) -> TranslationError:
        return _make_error(self.filename, code, message, tok, **kw)

    def peek(self, offset: int = 0) -> Optional[Token]:
        idx = self.pos + offset
        if 0 <= idx < self.n:
            return self.tokens[idx]
        return None

    def advance(self) -> Token:
        if self.pos >= self.n:
            raise self._err("E3004", "源文件意外结束（缺少 token）")
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def expect_text(self, text: str, code: str = "E3004",
                    message: Optional[str] = None) -> Token:
        tok = self.peek()
        if tok is None or tok.text != text:
            found = "文件结尾" if tok is None else repr(tok.text)
            raise self._err(
                code, message or f"此处期望 {text!r}，实际为 {found}", tok
            )
        self.pos += 1
        return tok

    def expect_ident(self, code: str, message: str) -> Token:
        tok = self.peek()
        if tok is None or tok.kind != "IDENT":
            raise self._err(code, message, tok)
        self.pos += 1
        return tok

    # -- 作用域 ------------------------------------------------------------
    def push_scope(self, kind: str = "block") -> None:
        self.scopes.append({})
        self.scope_kinds.append(kind)

    def pop_scope(self, end_offset: int) -> None:
        if not self.scopes:
            return
        scope = self.scopes.pop()
        self.scope_kinds.pop()
        for var in scope.values():
            var.scope_end = end_offset

    def lookup(self, name: str) -> Optional[VarInfo]:
        for scope in reversed(self.scopes):
            var = scope.get(name)
            if var is not None:
                return var
        return None

    def register_local(
        self,
        decl: Declarator,
        specs: DeclSpecs,
        decl_start_tok: Token,
        for_group: Optional[ForGroup],
    ) -> VarInfo:
        name = decl.name
        tok = decl.name_token
        if name in CLEAN_KEYWORDS:
            raise self._err(
                "E3008",
                f"变量名 {name!r} 是 clean/取消保留关键字（_scope/_clean），不能用作变量名",
                tok,
            )
        if name in C_KEYWORDS or name in VAR_MARKERS:
            raise self._err("E3004", f"非法变量名 {name!r}", tok)
        if name in self.all_declared_names:
            if name in {p.name for p in self.params}:
                raise self._err(
                    "E3008",
                    f"局部变量 {name!r} 与参数重名；参数名与函数内所有局部名必须全局唯一",
                    tok,
                )
            raise self._err(
                "E3008",
                f"函数内局部变量重名 {name!r}；不允许嵌套/兄弟作用域重名",
                tok,
            )
        if name.startswith(RESERVED_PREFIX):
            raise self._err(
                "E3008", f"用户标识符 {name!r} 使用了保留前缀 {RESERVED_PREFIX!r}", tok
            )
        if name == CORETVAL_NAME:
            raise self._err(
                "E3008", f"用户变量/参数不得占用保留名 {CORETVAL_NAME!r}", tok
            )
        storage = specs.storage if specs.storage in ("static", "extern") else "auto"
        fund = specs.fundamental_words()
        is_void = (fund == ["void"] and not decl.pointer_levels)
        if is_void:
            raise self._err("E3009", "void 类型不能用于变量声明", tok)
        var = VarInfo(
            name=name,
            token=tok,
            specs=specs,
            declarator=decl,
            is_param=False,
            storage=storage,
            marker=specs.marker,
            is_array=bool(decl.arrays),
            is_void=is_void,
            scope_start=for_group.token.start if for_group is not None else decl_start_tok.start,
            for_group=for_group,
            declared_scope_depth=len(self.scopes),
        )
        self.scopes[-1][name] = var
        self.all_declared_names.add(name)
        self.locals_order.append(var)
        if for_group is not None:
            for_group.vars.append(var)
        return var

    # -- 类型说明符与声明符 -------------------------------------------------
    def _spec_error_code(self, context: str, *, conflict: bool = False) -> str:
        if context == "return":
            return "E3002"
        if context == "param":
            return "E3003"
        return "E3009" if conflict else "E3004"

    def _validate_fundamental(self, words: List[str], context: str, tok: Token) -> None:
        if tuple(sorted(words)) not in _VALID_FUNDAMENTAL:
            raise self._err(
                self._spec_error_code(context),
                "不支持的/非法的类型说明符组合: " + " ".join(words),
                tok,
            )

    def parse_decl_specs(self, *, context: str) -> DeclSpecs:
        """解析声明说明符；context ∈ return/param/local。"""

        items: List[SpecItem] = []
        storage: Optional[str] = None
        marker: Optional[str] = None
        is_inline = False
        type_seen = False
        type_kind: Optional[str] = None
        fund_words: List[str] = []

        while self.pos < self.n:
            tok = self.peek()
            if tok is None or tok.kind != "IDENT":
                break
            w = tok.text

            if w in _UNSUPPORTED_DECL_KEYWORDS:
                raise self._err(
                    self._spec_error_code(context),
                    f"不支持的声明/类型说明符 {w!r}（不支持 _Atomic/_Noreturn/_Alignas/"
                    "_Static_assert/typeof/inline asm 等）",
                    tok,
                )

            if w in VAR_MARKERS:
                if context != "local":
                    raise self._err(
                        self._spec_error_code(context),
                        f"生命周期标记 {w!r} 只能用于局部变量声明",
                        tok,
                    )
                if marker is not None:
                    raise self._err(
                        "E3009",
                        f"_var_local 与 _var_frame 不能同时使用或重复出现（{marker} / {w}）",
                        tok,
                    )
                marker = w
                items.append(SpecItem("marker", [w], tok))
                self.pos += 1
                continue

            if w in ("static", "extern", "auto", "register", "typedef"):
                if context == "return":
                    if w not in ("static", "extern"):
                        raise self._err(
                            "E3002", f"async 函数返回说明符不支持 {w!r}", tok
                        )
                    if storage is not None:
                        raise self._err(
                            "E3002",
                            f"async 函数签名中的存储类冲突/重复: {storage} 与 {w}",
                            tok,
                        )
                    storage = w
                elif context == "param":
                    if w != "register":
                        raise self._err(
                            "E3003", f"async 函数参数不支持存储类 {w!r}", tok
                        )
                    if storage is not None:
                        raise self._err("E3003", f"参数存储类冲突/重复: {storage} 与 {w}", tok)
                    storage = w
                else:
                    if w == "typedef":
                        raise self._err(
                            "E3004",
                            "不支持局部 typedef；请把 typedef 移到文件作用域",
                            tok,
                        )
                    if storage is not None:
                        raise self._err(
                            "E3009",
                            f"局部声明的存储类冲突/重复: {storage} 与 {w}",
                            tok,
                        )
                    storage = w
                items.append(SpecItem("storage", [w], tok))
                self.pos += 1
                continue

            if w == "inline":
                if context == "return":
                    items.append(SpecItem("inline", ["inline"], tok))
                    is_inline = True
                    self.pos += 1
                    continue
                raise self._err(
                    self._spec_error_code(context),
                    "inline 只能用于函数返回说明符",
                    tok,
                )

            if w in TYPE_QUALIFIERS:
                if w == "restrict":
                    raise self._err(
                        self._spec_error_code(context),
                        "restrict 只能用于指针声明符（如 int * restrict p），不能作为声明说明符",
                        tok,
                    )
                items.append(SpecItem("qualifier", [w], tok))
                self.pos += 1
                continue

            if w in FUNDAMENTAL_KEYWORDS:
                if type_kind not in (None, "fundamental"):
                    raise self._err(
                        self._spec_error_code(context),
                        f"冲突的类型说明符: 已有 {type_kind} 类型，又出现 {w!r}",
                        tok,
                    )
                type_kind = "fundamental"
                type_seen = True
                fund_words.append(w)
                items.append(SpecItem("fundamental", [w], tok))
                self.pos += 1
                continue

            if w in ("struct", "union", "enum"):
                if type_seen:
                    raise self._err(
                        self._spec_error_code(context),
                        f"冲突的类型说明符: 又出现 {w!r}",
                        tok,
                    )
                self.pos += 1
                tag = self.peek()
                if tag is None or tag.kind != "IDENT" or tag.text in C_KEYWORDS:
                    raise self._err(
                        self._spec_error_code(context),
                        f"{w} 必须带具名标签（不支持匿名类型、内联类型定义或类型定义 {w} {{...}}）",
                        tag or tok,
                    )
                self.pos += 1
                if self.peek() is not None and self.peek().text == "{":
                    raise self._err(
                        self._spec_error_code(context),
                        f"不支持在声明或签名中定义 {w} {tag.text} {{...}}；请把类型定义移到文件作用域",
                        self.peek(),
                    )
                items.append(SpecItem("tag", [w, tag.text], tok))
                type_kind = "tag"
                type_seen = True
                continue

            if w in C_KEYWORDS:
                # sizeof 等不是声明说明符；让调用方按表达式/错误处理。
                break

            if not type_seen:
                # 未知 typedef 名（启发式；不考虑跨文件 typedef 表）
                items.append(SpecItem("typedef", [w], tok))
                type_kind = "typedef"
                type_seen = True
                self.pos += 1
                continue
            break

        if not type_seen:
            raise self._err(
                self._spec_error_code(context),
                "声明缺少类型说明符（不支持隐式 int；请显式写类型）",
                self.peek(),
            )
        if type_kind == "fundamental":
            first_type_tok = next(
                (it.token for it in items if it.kind == "fundamental"), self.peek()
            )
            self._validate_fundamental(fund_words, context, first_type_tok)
        if marker is not None and storage in ("static", "extern"):
            raise self._err(
                "E3009",
                f"{marker} 不得与 {storage} 同时用于同一局部变量",
                items[-1].token if items else self.peek(),
            )
        return DeclSpecs(
            items=items,
            storage=storage,
            marker=marker,
            is_inline=is_inline,
        )

    def parse_pointer_levels(self, *, context: str) -> List[PointerLevel]:
        levels: List[PointerLevel] = []
        while self.peek() is not None and self.peek().text == "*":
            star = self.advance()
            quals: List[str] = []
            while True:
                tok = self.peek()
                if tok is None or tok.kind != "IDENT":
                    break
                if tok.text in _UNSUPPORTED_DECL_KEYWORDS:
                    raise self._err(
                        self._spec_error_code(context),
                        f"指针限定符不支持 {tok.text!r}",
                        tok,
                    )
                if tok.text in TYPE_QUALIFIERS:
                    quals.append(tok.text)
                    self.pos += 1
                    continue
                break
            levels.append(PointerLevel(qualifiers=quals, tokens=[star]))
        return levels

    def parse_definition(self) -> ParsedFunction:
        async_tok = self.peek()
        if async_tok is None or async_tok.text != "_async":
            raise self._err("E3001", "内部错误：parse_definition 未从 _async 开始", async_tok)
        self.pos += 1
        ret_specs = self.parse_decl_specs(context="return")
        ret_ptrs = self.parse_pointer_levels(context="return")

        # 兼容旧的隐式 int 写法：_async foo(void) { ... }
        name_tok: Optional[Token] = None
        implicit_int = False
        if (
            self.peek() is not None
            and self.peek().text == "("
            and not ret_ptrs
            and ret_specs.storage is None
            and not ret_specs.is_inline
            and len(ret_specs.items) == 1
            and ret_specs.items[0].kind == "typedef"
        ):
            name_tok = ret_specs.items[0].token
            implicit_int = True
            ret_specs = DeclSpecs(
                items=[SpecItem("fundamental", ["int"], name_tok)],
                storage=None, marker=None, is_inline=False,
            )
        else:
            if ret_ptrs and self.peek() is not None and self.peek().text == "(":
                raise self._err(
                    "E3002",
                    "不支持返回函数指针的 async 函数（如 int (*f(void))(int)）",
                    self.peek(),
                )
            tok = self.peek()
            if tok is None or tok.kind != "IDENT" or tok.text in C_KEYWORDS:
                raise self._err(
                    "E3002",
                    "无法解析 async 函数名（返回类型/指针/函数指针签名不支持）",
                    tok,
                )
            name_tok = self.advance()
            if self.peek() is not None and self.peek().text == "[":
                raise self._err("E3002", "不支持返回数组的 async 函数", self.peek())

        assert name_tok is not None
        name = name_tok.text
        if name in CLEAN_KEYWORDS:
            raise self._err(
                "E3008",
                f"async 函数名 {name!r} 是 clean/取消保留关键字（_scope/_clean），不能使用",
                name_tok,
            )
        if name.startswith(RESERVED_PREFIX):
            raise self._err(
                "E3008", f"async 函数名 {name!r} 使用了保留前缀 {RESERVED_PREFIX!r}", name_tok
            )
        if name == CORETVAL_NAME:
            raise self._err("E3008", f"async 函数名不得为保留名 {CORETVAL_NAME!r}", name_tok)

        if self.peek() is None or self.peek().text != "(":
            nxt = self.peek()
            if nxt is not None and nxt.text == ";":
                raise self._err(
                    "E3001",
                    "不支持 _async 函数原型；_async 只能用于函数定义（需要 {...} 函数体）",
                    async_tok,
                )
            raise self._err(
                "E3001",
                "无法识别为 _async 函数定义：函数名后必须是参数列表与函数体 {...}",
                async_tok,
            )

        params = self.parse_params()
        nxt = self.peek()
        if nxt is not None and nxt.text in ("[", "("):
            raise self._err(
                "E3002",
                "不支持返回数组/函数/函数指针的 async 函数（函数名与参数列表后必须紧跟函数体 {...}）",
                nxt,
            )
        if nxt is None or nxt.text != "{":
            if nxt is not None and nxt.text == ";":
                raise self._err(
                    "E3001",
                    "不支持 _async 函数原型；_async 只能用于函数定义（需要 {...} 函数体）",
                    async_tok,
                )
            raise self._err(
                "E3001",
                "async 函数签名后必须紧跟函数体 {...}（不支持属性/宏修饰等）",
                async_tok,
            )
        lbrace = nxt

        fund = ret_specs.fundamental_words()
        is_void_ret = (fund == ["void"] and not ret_ptrs)
        if is_void_ret and ret_specs.marker is not None:
            raise self._err("E3002", "void async 函数签名不得带 _var_* 标记", name_tok)

        # 注册参数
        self.push_scope("params")
        for p in params:
            fund_p = p.specs.fundamental_words()
            if fund_p == ["void"] and not p.declarator.pointer_levels:
                raise self._err(
                    "E3003", "参数不能是裸 void 类型（无参数请写 (void) 或 ()）",
                    p.declarator.name_token,
                )
            var = VarInfo(
                name=p.declarator.name,
                token=p.declarator.name_token,
                specs=p.specs,
                declarator=p.declarator,
                is_param=True,
                storage="auto",
                marker=None,
                is_array=False,
                is_void=False,
                scope_start=lbrace.start,
                scope_end=0,
            )
            self.params.append(var)
            self.scopes[-1][var.name] = var
            self.all_declared_names.add(var.name)
        for var in self.params:
            var.scope_end = self.tokens[-1].end if self.tokens else 0

        # 先建立 header 占位（body 内的 return 校验需要签名信息），body 解析完成后回填 rbrace。
        header = FunctionHeader(
            name=name,
            name_tok=name_tok,
            async_tok=async_tok,
            return_specs=ret_specs,
            return_pointer_levels=ret_ptrs,
            return_type_text=_return_type_text(ret_specs, ret_ptrs) or "int",
            retval_type_text=_retval_type_text(ret_specs, ret_ptrs, is_void_ret),
            is_void_return=is_void_ret,
            params=params,
            storage=ret_specs.storage if ret_specs.storage in ("static", "extern") else None,
            is_inline=ret_specs.is_inline,
            lbrace=lbrace,
            rbrace=lbrace,
            end_line=lbrace.line,
        )
        self.header = header
        body = self.parse_block()
        rbrace = body.rbrace
        for var in self.params:
            var.scope_end = rbrace.end
        self.body = body
        self.end_tok = rbrace
        header.rbrace = rbrace
        header.end_line = rbrace.line

        self._validate_control_flow()
        return ParsedFunction(
            header=header,
            body=body,
            parser=self,
            start_index=self.start_idx,
            end_index=self.pos - 1,
        )

    def parse_params(self) -> List[ParamDecl]:
        self.expect_text("(", "E3002", "async 函数名后应为参数列表 '('")
        tok = self.peek()
        if tok is not None and tok.text == ")":
            self.pos += 1
            return []
        if (
            tok is not None and tok.text == "void"
            and self.peek(1) is not None and self.peek(1).text == ")"
        ):
            self.pos += 2
            return []

        params: List[ParamDecl] = []
        seen: Set[str] = set()
        while True:
            tok = self.peek()
            if tok is None:
                raise self._err(
                    "E3003", "参数列表在文件结尾处未结束",
                    self.tokens[-1] if self.tokens else None,
                )
            if tok.text == "...":
                raise self._err("E3003", "不支持可变参数 async 函数（...）", tok)
            if tok.text == ")":
                raise self._err("E3003", "参数列表中出现多余的逗号", tok)
            specs = self.parse_decl_specs(context="param")
            ptrs = self.parse_pointer_levels(context="param")
            p = self.peek()
            if p is None:
                raise self._err("E3003", "参数声明不完整", tok)
            if p.text == "(":
                raise self._err(
                    "E3003", "async 函数参数不支持函数指针/函数声明符", p
                )
            if p.text == "[":
                raise self._err("E3003", "async 函数参数不支持数组类型", p)
            if p.kind != "IDENT" or p.text in C_KEYWORDS:
                raise self._err(
                    "E3003", "每个 async 函数参数都必须具名（不支持未命名参数）", p
                )
            name_tok = self.advance()
            if name_tok.text in CLEAN_KEYWORDS:
                raise self._err(
                    "E3008",
                    f"参数名 {name_tok.text!r} 是 clean/取消保留关键字（_scope/_clean），不能使用",
                    name_tok,
                )
            if self.peek() is not None and self.peek().text in ("[", "("):
                raise self._err(
                    "E3003",
                    "async 函数参数不支持数组或函数声明符",
                    self.peek(),
                )
            if self.peek() is not None and self.peek().text == ":":
                raise self._err("E3003", "async 函数参数不支持位域/位域样式语法", self.peek())
            if name_tok.text in seen:
                raise self._err("E3003", f"参数重名: {name_tok.text!r}", name_tok)
            if name_tok.text.startswith(RESERVED_PREFIX):
                raise self._err(
                    "E3008", f"参数名 {name_tok.text!r} 使用了保留前缀 {RESERVED_PREFIX!r}", name_tok
                )
            if name_tok.text == CORETVAL_NAME:
                raise self._err("E3008", f"参数不得占用保留名 {CORETVAL_NAME!r}", name_tok)
            seen.add(name_tok.text)
            decl = Declarator(
                name=name_tok.text,
                name_token=name_tok,
                pointer_levels=ptrs,
                arrays=[],
                initializer=None,
            )
            params.append(ParamDecl(specs=specs, declarator=decl))
            nxt = self.peek()
            if nxt is None:
                raise self._err("E3003", "参数列表未闭合（缺少 ')'）", name_tok)
            if nxt.text == ",":
                self.pos += 1
                continue
            if nxt.text == ")":
                self.pos += 1
                break
            raise self._err(
                "E3003", f"参数列表中出现无法解析的 token {nxt.text!r}", nxt
            )
        return params

    # -- 局部声明 ----------------------------------------------------------
    def _is_decl_start(self) -> bool:
        tok = self.peek()
        if tok is None:
            return False
        if tok.kind != "IDENT":
            return False
        w = tok.text
        if w in ("if", "else", "while", "do", "for", "switch", "case", "default",
                 "break", "continue", "return", "goto", "sizeof", "_Alignof",
                 "_Generic", "_Pragma", "asm", "__asm", "__asm__", "typeof",
                 "__typeof", "__typeof__"):
            return False
        if w.startswith("_ctxgen_"):
            return True  # 让声明解析给出明确的保留名冲突
        if w in _DECL_START_KEYWORDS:
            return True
        if w in C_KEYWORDS:
            return False
        if self.lookup(w) is not None:
            return False
        # 文件内声明的 typedef 名：按声明起始解析（即使后面是括号声明符也要进入声明
        # 解析并明确报“不支持括号声明符”，绝不能当函数调用表达式放过）。
        if w in self.typedef_names:
            return True
        # 未知标识符：按“typedef 名开头”的启发式识别；检查函数指针声明形态先由调用方处理。
        nxt = self.peek(1)
        if nxt is None:
            return False
        if nxt.kind == "IDENT":
            if nxt.text in TYPE_QUALIFIERS or nxt.text in _UNSUPPORTED_DECL_KEYWORDS:
                return True
            return True
        if nxt.text in TYPE_QUALIFIERS or nxt.text in ("struct", "union", "enum"):
            return True
        if nxt.text == "*":
            j = 2
            while self.peek(j) is not None and (
                self.peek(j).text == "*" or self.peek(j).text in TYPE_QUALIFIERS
            ):
                j += 1
            after = self.peek(j)
            if after is not None and after.text == "(":
                # 未知 typedef（如头文件类型）的指针+括号声明符形态：
                # `T *(*p);` / `T *(*p)(void);` 明显是声明而非表达式；进入声明解析后
                # 由 _parse_declarator_head 报 E3004（不支持括号声明符）。
                depth = 1
                m = j + 1
                saw_star = False
                saw_ident = False
                while self.peek(m) is not None and depth > 0:
                    tm = self.peek(m)
                    if tm.text == "(":
                        depth += 1
                    elif tm.text == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    elif tm.text == "*":
                        saw_star = True
                    elif tm.kind == "IDENT" and tm.text not in C_KEYWORDS:
                        saw_ident = True
                    m += 1
                after2 = self.peek(m + 1)
                if (
                    saw_star
                    and saw_ident
                    and after2 is not None
                    and after2.text in (";", ",", "=", "[", "(", ")")
                ):
                    return True
                return False
            if after is None or after.kind != "IDENT":
                return False
            after2 = self.peek(j + 1)
            if after2 is None:
                return False
            return after2.text in ("=", ",", ";", "[", ")")
        if nxt.text == "(" and self._looks_like_funcptr_decl():
            return True
        return False

    def _looks_like_funcptr_decl(self) -> bool:
        """未知 typedef 名开头：`T (*fp)(...)` / `T (*arr)[...]` 形态识别为声明。"""

        if self.peek() is None or self.peek(1) is None or self.peek(1).text != "(":
            return False
        j = 2
        # 允许 (* const fp) 之类的限定符
        while self.peek(j) is not None and self.peek(j).text in TYPE_QUALIFIERS:
            j += 1
        if self.peek(j) is None or self.peek(j).text != "*":
            return False
        depth = 1
        k = 2
        while self.peek(k) is not None:
            t = self.peek(k).text
            if t == "(":
                depth += 1
            elif t == ")":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        after = self.peek(k + 1)
        return after is not None and after.text in ("(", "[")

    def _parse_declarator_head(self, *, context: str) -> Declarator:
        ptrs = self.parse_pointer_levels(context=context)
        tok = self.peek()
        if tok is None:
            raise self._err("E3004", "声明符不完整", None)
        if tok.text == "(":
            raise self._err(
                "E3004",
                "不支持函数指针/带括号的局部声明符；请改用普通指针或 typedef 类型",
                tok,
            )
        if tok.kind != "IDENT" or tok.text in C_KEYWORDS:
            raise self._err("E3004", f"无法解析声明符（期望变量名，实际为 {tok.text!r}）", tok)
        name_tok = self.advance()
        arrays: List[ArraySuffix] = []
        while self.peek() is not None and self.peek().text == "[":
            open_tok = self.advance()
            dim: List[Token] = []
            depth = 1
            close_tok: Optional[Token] = None
            while self.pos < self.n:
                t = self.tokens[self.pos]
                if t.text == "[":
                    depth += 1
                elif t.text == "]":
                    depth -= 1
                    if depth == 0:
                        close_tok = t
                        self.pos += 1
                        break
                dim.append(t)
                self.pos += 1
            if close_tok is None:
                raise self._err("E3004", "数组声明符缺少 ']'", open_tok)
            arrays.append(ArraySuffix(dim_tokens=dim, open_tok=open_tok,
                                      close_tok=close_tok, is_empty=(len(dim) == 0)))
        if self.peek() is not None and self.peek().text == "(":
            raise self._err(
                "E3004",
                "不支持在 async 函数体内声明/定义函数（函数指针请改用 typedef 或移出函数）",
                self.peek(),
            )
        if self.peek() is not None and self.peek().text == ":":
            raise self._err("E3004", "不支持位域声明", self.peek())
        return Declarator(
            name=name_tok.text,
            name_token=name_tok,
            pointer_levels=ptrs,
            arrays=arrays,
            initializer=None,
        )

    def parse_declaration(
        self,
        *,
        consume_semicolon: bool = True,
        is_for_init: bool = False,
        for_group: Optional[ForGroup] = None,
    ) -> DeclStmt:
        start_tok = self.peek()
        assert start_tok is not None
        specs = self.parse_decl_specs(context="local")
        if self.in_clean:
            if specs.storage in ("static", "extern"):
                raise self._err(
                    "E3013",
                    f"_clean 内不允许 {specs.storage} 局部声明（清理必须同步完成，不能依赖持久化/外部状态）",
                    start_tok,
                )
            if specs.marker in VAR_MARKERS:
                raise self._err(
                    "E3013",
                    f"_clean 内不允许生命周期标记 {specs.marker!r}（clean 内局部无需/不能标注）",
                    start_tok,
                )
        decls: List[Declarator] = []
        vars_: List[VarInfo] = []
        await_init: Optional[Initializer] = None
        while True:
            decl = self._parse_declarator_head(context="local")
            # 数组大小表达式：先解析/校验（VLA 检查），再注册变量。
            for arr in decl.arrays:
                if not arr.is_empty:
                    self._resolve_tokens(arr.dim_tokens, validate_expr=True)
                    for t in arr.dim_tokens:
                        if t.start in self.resolve_map:
                            var_ref = self.resolve_map[t.start]
                            raise self._err(
                                "E3009",
                                f"数组大小表达式引用了当前函数的局部变量/参数 {var_ref.name!r}，"
                                "属于 VLA，不支持；请改用宏/外部常量",
                                t,
                            )
            var = self.register_local(decl, specs, start_tok, for_group)
            init: Optional[Initializer] = None
            if self.peek() is not None and self.peek().text == "=":
                self.advance()
                init, await_call = self._parse_local_initializer(
                    specs=specs,
                    decl=decl,
                    var=var,
                    start_tok=start_tok,
                    is_for_init=is_for_init,
                )
                decl.initializer = init
                if init is not None and init.kind == "await":
                    await_init = init
                    # 检查是否还有多声明符
                    nxt = self.peek()
                    if nxt is not None and nxt.text == ",":
                        raise self._err(
                            "E3005",
                            "声明初始化挂起仅支持单声明符；请拆成多条声明，或先声明再用 `lhs = _await ...;`",
                            nxt,
                        )
            # 不完整数组：[] 必须带初始化器
            if any(a.is_empty for a in decl.arrays) and init is None:
                raise self._err(
                    "E3004",
                    f"数组 {decl.name!r} 使用空长度 [] 时必须带初始化器（C 由初始化器推断长度）",
                    decl.name_token,
                )
            decls.append(decl)
            vars_.append(var)
            nxt = self.peek()
            if nxt is None:
                raise self._err("E3004", "声明在文件结尾处未结束（缺少 ';'）", decl.name_token)
            if nxt.text == ",":
                if await_init is not None:
                    raise self._err(
                        "E3005", "声明初始化挂起仅支持单声明符", nxt
                    )
                self.pos += 1
                continue
            break
        if await_init is not None and len(decls) != 1:
            raise self._err(
                "E3005",
                "声明初始化挂起仅支持单声明符；请拆成多条声明，或先声明再用 `lhs = _await ...;`",
                decls[1].name_token if len(decls) > 1 else decls[0].name_token,
            )
        semi: Optional[Token] = None
        if consume_semicolon:
            semi = self.peek()
            if semi is None or semi.text != ";":
                raise self._err(
                    "E3004",
                    "局部声明缺少分号 ';'",
                    semi or (decls[-1].name_token if decls else start_tok),
                )
            self.pos += 1
        stmt = DeclStmt(
            specs=specs,
            declarators=decls,
            vars=vars_,
            first_tok=start_tok,
            semi=semi or (self.tokens[self.pos - 1] if self.pos > 0 else start_tok),
            is_for_init=is_for_init,
        )
        if await_init is not None:
            # 声明初始化挂起：返回 DeclStmt，后续在语句层转换为 DeclAwaitStmt。
            stmt._await_init = await_init  # type: ignore[attr-defined]
            stmt._await_var = vars_[0]     # type: ignore[attr-defined]
        return stmt

    def _parse_local_initializer(
        self,
        *,
        specs: DeclSpecs,
        decl: Declarator,
        var: VarInfo,
        start_tok: Token,
        is_for_init: bool,
    ) -> Tuple[Optional[Initializer], Optional[AwaitCall]]:
        tok = self.peek()
        if tok is None:
            raise self._err("E3004", "'=' 后缺少初始化器", decl.name_token)
        if tok.kind == "IDENT" and tok.text in SUSPEND_KEYWORDS:
            if self.in_clean:
                raise self._err(
                    "E3013",
                    f"_clean 内不允许挂起初始化 {tok.text!r}；_clean 必须同步执行完成",
                    tok,
                )
            if tok.text == "_yield":
                raise self._err(
                    "E3005",
                    "不支持用 _yield() 初始化变量；_yield() 只能单独成句（或改用 _await/_await_static 接收返回值）",
                    tok,
                )
            if specs.storage in ("static", "extern"):
                raise self._err(
                    "E3009",
                    f"{specs.storage} 局部变量的初始化器不能包含 _await/_await_static（生成的 C 不合法/语义不清）；"
                    "请改为先声明再赋值，或改用普通自动局部变量",
                    tok,
                )
            if is_for_init:
                raise self._err(
                    "E3005",
                    "for 头初始化中不支持挂起调用；请把 `_await` 移到循环体/循环之前",
                    tok,
                )
            if decl.is_array():
                raise self._err(
                    "E3005",
                    "声明初始化挂起仅支持非数组变量；请先用临时标量接收，再在循环/语句中填充数组",
                    tok,
                )
            call = self._parse_await_call()
            nxt = self.peek()
            if nxt is None or nxt.text not in (";", ","):
                raise self._err(
                    "E3005",
                    "初始化器必须恰好是整个挂起调用；不支持 _await f() + 1、f(_await g()) 等表达式",
                    nxt or tok,
                )
            init = Initializer(kind="await", tokens=[], await_call=call)
            var.self_await_ref = self._await_refs_var(call, var)
            return init, call

        toks = self._collect_initializer_tokens()
        if not toks:
            raise self._err("E3004", "'=' 后缺少初始化表达式", tok)
        has_suspend = any(t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS for t in toks)
        if has_suspend:
            if self.in_clean:
                raise self._err(
                    "E3013",
                    "_clean 内不允许出现挂起关键字；_clean 必须同步执行完成",
                    next(t for t in toks if t.text in SUSPEND_KEYWORDS),
                )
            if specs.storage in ("static", "extern"):
                raise self._err(
                    "E3009",
                    f"{specs.storage} 局部变量的初始化器不能包含 _await/_await_static；请改为先声明再赋值",
                    next(t for t in toks if t.text in SUSPEND_KEYWORDS),
                )
            raise self._err(
                "E3005",
                "挂起调用只能作为语句、简单赋值 RHS 或单个声明初始化器；"
                "不支持在初始化表达式中嵌套/参与运算",
                next(t for t in toks if t.text in SUSPEND_KEYWORDS),
            )
        if toks[0].text == "{":
            # 找到与首个 '{' 配对的 '}'，要求它就是最后一个 token
            depth = 0
            close_idx = -1
            for idx, t in enumerate(toks):
                if t.text == "{":
                    depth += 1
                elif t.text == "}":
                    depth -= 1
                    if depth == 0:
                        close_idx = idx
                        break
            if close_idx != len(toks) - 1:
                raise self._err(
                    "E3004", "花括号初始化列表后存在多余 token；不支持该初始化语法", toks[0]
                )
            if len(toks) == 2:
                raise self._err(
                    "E3004", "不支持空花括号初始化列表 {}（非 C99 合法初始化）", toks[0]
                )
            self._resolve_tokens(toks, validate_expr=False)
            return Initializer(kind="brace", tokens=toks), None
        self._resolve_tokens(toks, validate_expr=True)
        return Initializer(kind="expr", tokens=toks), None

    def _collect_initializer_tokens(self) -> List[Token]:
        toks: List[Token] = []
        depth = 0
        while self.pos < self.n:
            t = self.tokens[self.pos]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if depth == 0 and t.text in (",", ";"):
                break
            if t.text in ("(", "[", "{"):
                depth += 1
                toks.append(t)
                self.pos += 1
                continue
            if t.text in (")", "]", "}"):
                if depth == 0:
                    break
                depth -= 1
                toks.append(t)
                self.pos += 1
                continue
            toks.append(t)
            self.pos += 1
        if depth != 0:
            raise self._err(
                "E3004", "初始化器中的括号/方括号/花括号不匹配", toks[-1] if toks else None
            )
        return toks

    def _await_refs_var(self, call: AwaitCall, var: VarInfo) -> bool:
        for toks in (call.obj_tokens, call.args_tokens):
            for t in toks:
                v = self.resolve_map.get(t.start)
                if v is var:
                    return True
        return False

    def _register_step(self, call: AwaitCall, *, receiver_name: Optional[str],
                       receiver_var: Optional[str], receiver_kind: Optional[str],
                       declares: bool = False) -> Tuple[int, StepInfo]:
        self.next_step += 1
        self.suspend_count += 1
        self.suspend_tokens.append(call.tok)
        info = StepInfo(
            step=self.next_step,
            kind=call.kind,
            line=call.tok.line,
            column=call.tok.column,
            callee=call.callee,
            receiver_name=receiver_name,
            receiver_var=receiver_var,
            receiver=receiver_name,
            receiver_kind=receiver_kind,
            has_receiver=receiver_name is not None,
            declares=declares,
            callee_line=call.callee_tok.line if call.callee_tok is not None else 0,
            callee_column=call.callee_tok.column if call.callee_tok is not None else 0,
        )
        self.steps.append(info)
        return info.step, info

    # -- 表达式解析工具与保守语法校验 -------------------------------------
    def _starts_operand(self, tok: Token) -> bool:
        if tok.kind in ("IDENT", "NUMBER", "STRING", "CHAR"):
            return True
        return tok.text in _OPERAND_START

    def _starts_primary_operand(self, tok: Token) -> bool:
        if tok.kind in ("IDENT", "NUMBER", "STRING", "CHAR"):
            return True
        # 注意：'(' 表示函数调用/分组，与前一个操作数相邻是合法的，不参与“缺少运算符”检查
        return tok.text == "{"

    def _ends_operand(self, tok: Token) -> bool:
        if tok.kind in ("NUMBER", "STRING", "CHAR"):
            return True
        if tok.kind == "IDENT":
            if tok.text in ("sizeof",):
                return False
            return True
        return tok.text in (")", "]", "}", "++", "--")

    def _adjacency_allowed(self, prev: Token, cur: Token) -> bool:
        if prev.text == ")":
            # 类型转换/括号表达式后可以接操作数（如 (int)x、(void)0、(f)(x)）
            return True
        if prev.text in ("]", "}"):
            return False
        if prev.text in ("++", "--"):
            return True  # 前缀形式；位置合法性由运算符规则处理
        if prev.kind == "STRING" and cur.kind == "STRING":
            return True
        if prev.kind == "IDENT":
            if prev.text == "sizeof":
                return True
            if prev.text in _TYPEISH_KEYWORDS and cur.kind == "IDENT":
                return True
            if cur.kind == "IDENT" and cur.text in TYPE_QUALIFIERS:
                return True
            return False
        return False

    def _in_typeish_paren(self, paren_first: List[Optional[str]]) -> bool:
        for first in paren_first:
            if first is None:
                continue
            if first in _TYPEISH_KEYWORDS:
                return True
            if first not in C_KEYWORDS:
                return True
        return False

    def _validate_expr_tokens(self, toks: Sequence[Token]) -> None:
        """保守的表达式语法校验：捕获明显畸形输入，不追求完整 C 类型/语法检查。"""

        n = len(toks)
        if n == 0:
            return

        def err(message: str, tok: Optional[Token]) -> None:
            raise self._err("E3004", f"表达式语法错误：{message}", tok or toks[0])

        first = toks[0]
        last = toks[-1]
        if first.text in (")", "]", "}", ".", "->", "[", "{", "#", "##"):
            error_tok = first
            err(f"表达式不能以 {first.text!r} 开头", error_tok)
        if first.kind == "PUNCT" and first.text in _BINARY_ONLY_LEADING:
            err(f"表达式不能以运算符 {first.text!r} 开头", first)
        if last.kind == "PUNCT" and (
            last.text in _BINARY_ONLY_LEADING
            or last.text in ("(", "[", ".", "->", "#", "##")
        ):
            err(f"表达式不能以运算符 {last.text!r} 结尾", last)
        if last.kind == "IDENT" and last.text == "sizeof":
            err("sizeof 缺少操作数", last)
        if last.text in ("++", "--") and n > 1 and not self._ends_operand(toks[-2]):
            err(f"运算符 {last.text!r} 缺少操作数", last)

        paren_depth = 0
        bracket_depth = 0
        ternary = 0
        paren_first: List[Optional[str]] = []
        need_paren_first = False
        prev: Optional[Token] = None
        last_incdec_prefix = False
        idx = 0
        while idx < n:
            t = toks[idx]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if need_paren_first and paren_first:
                if t.text == ")":
                    need_paren_first = False
                else:
                    paren_first[-1] = t.text
                    need_paren_first = False

            # 跳过花括号区域（复合字面量的初始化列表/嵌套初始化列表）
            if t.text == "{":
                depth = 1
                j = idx + 1
                while j < n:
                    if toks[j].text == "{":
                        depth += 1
                    elif toks[j].text == "}":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                if j >= n:
                    err("花括号不匹配", t)
                prev = toks[j]
                last_incdec_prefix = False
                idx = j + 1
                continue
            if t.text == "}":
                err("多余的 '}'", t)

            if t.text == "(":
                paren_depth += 1
                paren_first.append(None)
                need_paren_first = True
            elif t.text == ")":
                if paren_depth == 0:
                    err("多余的 ')'", t)
                paren_depth -= 1
                paren_first.pop()
                need_paren_first = False
            elif t.text == "[":
                bracket_depth += 1
            elif t.text == "]":
                if bracket_depth == 0:
                    err("多余的 ']'", t)
                bracket_depth -= 1

            if t.text in ("#", "##"):
                err("表达式中不支持 '#'/'##'", t)

            if t.text == "?":
                ternary += 1
            elif t.text == ":":
                if ternary == 0:
                    err("':' 没有对应的 '?'（case 范围/位域等语法不支持）", t)
                ternary -= 1

            nxt = toks[idx + 1] if idx + 1 < n else None

            if t.kind == "PUNCT" and t.text in _OPERATOR_NEEDS_OPERAND:
                if t.text in ("++", "--"):
                    # 若前一个 token 是操作数结尾（标识符/字面量/)/]/} 等），
                    # 这是后置自增/自减：后面可以跟任意二元运算符、分隔符或结束，
                    # 例如 i++ + 1、i++ * 2、i++ & 3、i+++j、i++ - 1。
                    # 仅当前一 token 不是操作数结尾时，才把它当作前置 ++/--，
                    # 此时必须紧跟一个操作数（允许 + - * & 等一元起点）。
                    prev_ends = prev is not None and self._ends_operand(prev)
                    last_incdec_prefix = not prev_ends
                    if not prev_ends:
                        if nxt is None or not self._starts_operand(nxt):
                            err(f"运算符 {t.text!r} 缺少操作数", t)
                else:
                    if nxt is None:
                        err(f"运算符 {t.text!r} 缺少右操作数", t)
                    if not self._starts_operand(nxt):
                        if (
                            t.text == "*"
                            and nxt.text in (")", "[")
                            and self._in_typeish_paren(paren_first)
                        ):
                            pass
                        else:
                            err(
                                f"运算符 {t.text!r} 后缺少合法操作数（实际为 {nxt.text!r}）",
                                t,
                            )

            if t.text in (".", "->"):
                if nxt is None or nxt.kind != "IDENT":
                    err(f"成员运算符 {t.text!r} 后必须是成员名", t)

            if t.kind == "IDENT" and t.text == "sizeof":
                if nxt is None or not (self._starts_operand(nxt) or nxt.text == "("):
                    err("sizeof 后缺少合法操作数", t)

            if t.text == "[":
                if nxt is None:
                    err("'[' 缺少下标表达式", t)
                elif nxt.text == "]":
                    if not self._in_typeish_paren(paren_first):
                        err("空下标 [] 只能出现在类型名中", t)
                elif nxt.text in (",", ";") or not self._starts_operand(nxt):
                    err("'[' 后缺少合法下标表达式", t)

            if t.text == "(":
                if nxt is not None and nxt.text == ")":
                    if prev is None or not self._ends_operand(prev):
                        err("空括号 () 只能用于函数调用", t)
                elif nxt is not None and not self._starts_operand(nxt):
                    err("'(' 后必须是表达式或类型名", t)

            if prev is not None and self._ends_operand(prev):
                if self._starts_primary_operand(t):
                    if prev.text in ("++", "--"):
                        # 只有前置 ++/-- 才能紧邻操作数；后置（如 i++ j）必须报错。
                        if not last_incdec_prefix:
                            err(
                                f"{prev.text!r} 与 {t.text!r} 之间缺少运算符/分隔符",
                                t,
                            )
                    elif not self._adjacency_allowed(prev, t):
                        err(
                            f"{prev.text!r} 与 {t.text!r} 之间缺少运算符/分隔符",
                            t,
                        )

            if not (t.kind == "PUNCT" and t.text in ("++", "--")):
                last_incdec_prefix = False
            prev = t
            idx += 1

        if paren_depth != 0:
            err("括号不匹配（缺少 ')'）", toks[-1])
        if bracket_depth != 0:
            err("方括号不匹配（缺少 ']'）", toks[-1])
        if ternary != 0:
            err("条件表达式缺少 ':'", toks[-1])

    def _looks_like_offsetof_type(self, toks: Sequence[Token]) -> bool:
        """offsetof 第一实参是否像类型名（用于安全识别成员设计器）。"""

        if not toks:
            return False
        type_words = set(_TYPEISH_KEYWORDS) | {"_Bool", "_Complex", "_Imaginary"}
        if any(t.kind == "IDENT" and t.text in type_words for t in toks):
            return True
        # 单个未知 typedef 名（可带 * 指针）：offsetof(mytype, member)
        idents = [t for t in toks if t.kind == "IDENT"]
        return len(idents) == 1 and all(t.kind == "IDENT" or t.text == "*" for t in toks)

    def _offsetof_skip_ranges(self, toks: Sequence[Token]) -> List[Tuple[int, int]]:
        """找出 `offsetof(type, member-designator)` / `__builtin_offsetof(...)` 的范围。

        C 标准把 offsetof 定义为宏，成员设计器里的标识符是成员名而非表达式变量；
        该范围内不参与活动局部解析、改写、取地址标记与活跃性使用提取。
        仅识别恰好两个顶层实参且首参为类型样式、名字后紧跟 '(' 的调用，避免误伤
        同名的普通函数调用。
        """

        ranges: List[Tuple[int, int]] = []
        n = len(toks)
        i = 0
        while i < n:
            t = toks[i]
            if (
                t.kind == "IDENT"
                and t.text in ("offsetof", "__builtin_offsetof")
                and i + 1 < n
                and toks[i + 1].text == "("
                and not (i > 0 and toks[i - 1].text in (".", "->"))
            ):
                depth = 1
                j = i + 2
                comma_pos: Optional[int] = None
                comma_count = 0
                while j < n and depth > 0:
                    tj = toks[j]
                    if tj.text == "(":
                        depth += 1
                    elif tj.text == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    elif tj.text == "," and depth == 1:
                        comma_count += 1
                        if comma_pos is None:
                            comma_pos = j
                    j += 1
                if depth == 0 and comma_count == 1 and comma_pos is not None:
                    first = toks[i + 2:comma_pos]
                    second = toks[comma_pos + 1:j]
                    if second and self._looks_like_offsetof_type(first):
                        ranges.append((i, j))
                        i = j + 1
                        continue
            i += 1
        return ranges

    def _sizeof_skip_ranges(self, toks: Sequence[Token]) -> List[Tuple[int, int]]:
        """找出 `sizeof` 操作数的 token 区间（含 sizeof 本身；操作数不求值）。

        `sizeof(type)`、`sizeof(expr)`、`sizeof expr` 内不进行数组退化/取地址求值，
        因此这些区间不产生地址逃逸事件。下标表达式以及数组维度若出现在未求值操作数
        内同样跳过（保守方向只会少标，不影响真实运行时求值的表达式）。
        """

        ranges: List[Tuple[int, int]] = []
        n = len(toks)
        i = 0
        while i < n:
            t = toks[i]
            if t.kind != "IDENT" or t.text != "sizeof":
                i += 1
                continue
            j = i + 1
            if j >= n:
                ranges.append((i, i))
                i += 1
                continue
            if toks[j].text == "(":
                close = self._match_group(toks, j)
                if close < 0:
                    ranges.append((i, n - 1))
                    break
                k = close + 1
            else:
                k = j
                while k < n and toks[k].text in (
                    "+", "-", "*", "&", "!", "~", "++", "--", "sizeof",
                ):
                    k += 1
                if k >= n:
                    ranges.append((i, n - 1))
                    break
                if toks[k].text == "(":
                    close = self._match_group(toks, k)
                    k = (close + 1) if close >= 0 else n
                elif toks[k].kind in ("IDENT", "NUMBER", "STRING", "CHAR"):
                    k += 1
                else:
                    ranges.append((i, k))
                    i = k + 1
                    continue
            # sizeof 操作数可能带下标/成员/调用等后缀链，一并视为未求值。
            while k < n:
                if toks[k].text in (".", "->"):
                    k += 2
                elif toks[k].text in ("[", "("):
                    close = self._match_group(toks, k)
                    k = (close + 1) if close >= 0 else n
                else:
                    break
            ranges.append((i, min(n - 1, k - 1)))
            i = max(i + 1, k)
        return ranges

    def escape_events(self, toks: Optional[Sequence[Token]]) -> Dict[str, Token]:
        """收集表达式中按运行时求值可能发生的地址逃逸事件（变量名 -> 首个事件 token）。

        * 一元 `&` 的基对象（`&x`、`&(x)`、`&s.f`、`&arr[i]`、`(cast)&x`、`*&x` 等，
          由 `_amp_is_unary`/`_unary_address_base` 判定；`&*p` 抵消不标）；
        * 数组名在表达式中的使用（数组退化/取元素地址；`sizeof`/`offsetof` 内不求值，
          不计入）。`&arr[i]` 的基对象与数组名使用都指向 arr。

        这些只是“地址可能被算出/交出”的事件；是否真正跨挂起由 CFG 前向 may 分析判定。
        """

        events: Dict[str, Token] = {}
        if not toks:
            return events
        skip_ranges = self._offsetof_skip_ranges(toks) + self._sizeof_skip_ranges(toks)

        def skipped(idx: int) -> bool:
            return any(lo <= idx <= hi for lo, hi in skip_ranges)

        for idx, t in enumerate(toks):
            if skipped(idx):
                continue
            if t.text == "&":
                if self._amp_is_unary(toks, idx):
                    base = self._unary_address_base(toks, idx + 1)
                    if base is not None:
                        var = self.resolve_map.get(base.start)
                        if var is not None:
                            events.setdefault(var.name, base)
                continue
            if t.kind != "IDENT":
                continue
            var = self.resolve_map.get(t.start)
            if var is None or not var.is_array:
                continue
            prev = toks[idx - 1].text if idx > 0 else None
            if prev in (".", "->", "struct", "union", "enum"):
                continue
            events.setdefault(var.name, t)
        return events

    def _resolve_tokens(self, toks: Sequence[Token], *, validate_expr: bool = True) -> None:
        """解析表达式/初始化器中的标识符（只解析活动局部/参数），标记一元取地址基对象并校验。"""

        if not toks:
            return
        skip_ranges = self._offsetof_skip_ranges(toks)

        def skipped(idx: int) -> bool:
            return any(lo <= idx <= hi for lo, hi in skip_ranges)

        for idx, t in enumerate(toks):
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if t.kind != "IDENT":
                continue
            w = t.text
            if w in CLEAN_KEYWORDS:
                prev = toks[idx - 1].text if idx > 0 else None
                if prev not in (".", "->", "struct", "union", "enum"):
                    if self.in_clean:
                        raise self._err(
                            "E3013",
                            f"_clean 内不允许出现 {w!r}（不能嵌套 _scope/_clean）",
                            t,
                        )
                    raise self._err(
                        "E3012",
                        f"{w!r} 是 _scope/_clean 语句关键字，不能出现在表达式/挂起实参/初始化等位置",
                        t,
                    )
            if w == "_async":
                if self.in_clean:
                    raise self._err(
                        "E3013", "_clean 内不允许 _async（不支持的异步/嵌套定义）", t
                    )
                raise self._err(
                    "E3001",
                    "async 函数体内不允许出现 _async（不支持嵌套/函数内 async 声明）",
                    t,
                )
            if w in SUSPEND_KEYWORDS:
                if self.in_clean:
                    raise self._err(
                        "E3013",
                        f"_clean 内不允许挂起关键字 {w!r}；_clean 必须同步执行完成",
                        t,
                    )
                raise self._err(
                    "E3005",
                    f"挂起关键字 {w!r} 只能出现在受支持的挂起语句形态中（单独成句、简单赋值 RHS、"
                    "单个变量声明初始化器）；不支持嵌套在表达式/实参/条件/return 中，请改写",
                    t,
                )
            if w in VAR_MARKERS:
                raise self._err(
                    "E3009", f"生命周期标记 {w!r} 只能用于局部变量声明", t
                )
            if w in UNSUPPORTED_BODY_KEYWORDS:
                raise self._err(
                    "E3004",
                    f"async 函数体内不支持 {w!r}（_Generic/_Pragma/_Static_assert/inline asm/"
                    "typeof/属性等）",
                    t,
                )
            if w in ("#", "##"):
                raise self._err("E3004", "表达式中不支持 '#'/'##'", t)

        for idx, t in enumerate(toks):
            if skipped(idx):
                continue
            if t.text in ("#", "##"):
                raise self._err("E3004", "表达式中不支持 '#'/'##'", t)
            if t.kind != "IDENT":
                continue
            w = t.text
            if w in C_KEYWORDS or w in VAR_MARKERS:
                continue
            prev = toks[idx - 1].text if idx > 0 else None
            if prev in (".", "->"):
                continue
            if prev in ("struct", "union", "enum"):
                continue
            var = self.lookup(w)
            if var is not None:
                self.resolve_map[t.start] = var

        active_tokens = [t for idx, t in enumerate(toks) if not skipped(idx)]
        self._mark_address_taken(active_tokens)

        if validate_expr:
            self._validate_expr_tokens(toks)

    # -- 取地址逃逸分析（task-12：仅一元 & 标记其基对象） ----------------------
    def _mark_address_taken(self, toks: Sequence[Token]) -> None:
        """只把一元取地址 `&` 的基对象标为 address_taken；二元按位 `&` 不标记。

        `a & b`、`a & (~b)`、`p & 3` 等按位与表达式的操作数不会被标记；同表达式里
        其他按值变量也不受影响（`_await f(&x, y)` 只标记 x，y 由普通活跃性决定）。
        """

        for idx, t in enumerate(toks):
            if t.text != "&" or not self._amp_is_unary(toks, idx):
                continue
            base = self._unary_address_base(toks, idx + 1)
            if base is None:
                continue
            var = self.resolve_map.get(base.start)
            if var is not None:
                var.address_taken = True

    def _amp_is_unary(self, toks: Sequence[Token], idx: int) -> bool:
        """按 C 表达式上下文判断 toks[idx] 的 `&` 是一元取地址还是二元按位与。"""

        if idx <= 0:
            return True
        prev = toks[idx - 1]
        if prev.kind == "PUNCT":
            if prev.text == ")":
                # `(type)&x` 的 `)` 结束的是类型名 → 后面的 & 是一元；
                # `(x) & y`、`f() & x`、`sizeof(int) & x` 的 `)` 结束的是操作数 → 二元。
                return self._paren_before_is_cast(toks, idx - 1)
            if prev.text in ("]", "}", "++", "--"):
                return False
            return True
        if prev.kind == "IDENT":
            # 普通标识符（变量/函数/成员）结束操作数；`sizeof &x` 不是合法 C，按一元保守处理。
            return prev.text == "sizeof"
        return False

    def _paren_before_is_cast(self, toks: Sequence[Token], close_idx: int) -> bool:
        """`toks[close_idx] == ')'`：判断该括号闭合的是否为类型转换 `(type)`。"""

        depth = 0
        open_idx = -1
        for k in range(close_idx, -1, -1):
            if toks[k].text == ")":
                depth += 1
            elif toks[k].text == "(":
                depth -= 1
                if depth == 0:
                    open_idx = k
                    break
        if open_idx < 0 or open_idx == close_idx:
            return False
        if open_idx > 0 and toks[open_idx - 1].kind == "IDENT":
            # `f(...)`、`sizeof(...)` 等：`)` 结束一个操作数，不可能在此构成转换。
            return False
        return self._group_is_type_name(toks[open_idx + 1:close_idx])

    def _group_is_type_name(self, toks: Sequence[Token]) -> bool:
        """判断括号内 token 序列是否像类型名（区分 `(T)&x` 与 `(x) & y`）。

        规则：组内出现已解析的局部/参数（类型名不会引用变量）→ 表达式；出现类型
        关键字/限定符 → 类型名；单标识符若为文件 typedef 或未知（可能是头文件
        typedef，如 `(uint32_t)&x`）→ 类型名；指针星号仅在像声明符的位置
        （`T *`、`T **`、`(*)(...)`、`T *[N]`）才算类型名，避免把 `(g * h)` 这类
        全局变量乘法误判；含 `sizeof`/数字/大括号 → 表达式。未知单标识符保守按
        类型名处理：`(global) & y` 可能把 y 多标为地址逃逸（保守方向），但不会漏掉
        头文件 typedef 的真实取地址 `(uint32_t)&x`。
        """

        if not toks:
            return False
        for i, t in enumerate(toks):
            if t.kind == "IDENT" and t.start in self.resolve_map:
                prev = toks[i - 1].text if i > 0 else None
                if prev not in ("struct", "union", "enum"):
                    return False
        for t in toks:
            if t.kind == "IDENT" and t.text == "sizeof":
                return False
            if t.text in ("{", "}"):
                return False
            if t.kind == "IDENT" and t.text in _TYPEISH_KEYWORDS:
                return True
        if len(toks) == 1 and toks[0].kind == "IDENT":
            return toks[0].text not in C_KEYWORDS
        for i, t in enumerate(toks):
            if t.text != "*":
                continue
            nxt = toks[i + 1] if i + 1 < len(toks) else None
            if nxt is None or nxt.text in (")", "]", "*") or (
                nxt.kind == "IDENT" and nxt.text in ("const", "volatile", "restrict")
            ):
                return True
        return False

    def _unary_address_base(self, toks: Sequence[Token], start: int) -> Optional[Token]:
        """返回一元 `&` 操作数的基对象标识符；`&*p` 无变量地址逃逸时返回 None。

        覆盖 `&x`、`&(x)`、`&s.field`、`&arr[i]`、`&buffer`、`&p->field`；对
        `&*p`（取地址与解引用抵消）不标记 p；嵌套的 `&`（如 `*&x`、`&*&x`）由
        主循环按各自的 token 独立处理。
        """

        n = len(toks)
        i = start
        if i >= n:
            return None
        t = toks[i]
        if t.text == "*":
            return None
        if t.kind == "IDENT":
            if t.text in C_KEYWORDS or t.text in VAR_MARKERS:
                return None
            if i + 1 < n and toks[i + 1].text == "(":
                return None  # f(...) 调用结果不是可取地址的变量
            base: Optional[Token] = t
            i += 1
        elif t.text == "(":
            close = self._match_group(toks, i)
            if close < 0:
                return None
            inner = toks[i + 1:close]
            if self._group_is_type_name(inner):
                return None  # 转换 / 复合字面量，没有变量基对象
            base = self._unary_address_base(inner, 0)
            if base is None:
                return None
            i = close + 1
        else:
            return None
        # 后缀成员/下标链不改变基对象（调用结果则不再视为变量）
        while i < n:
            if toks[i].text in (".", "->"):
                if i + 1 >= n or toks[i + 1].kind != "IDENT":
                    break
                i += 2
            elif toks[i].text == "[":
                close = self._match_group(toks, i)
                if close < 0:
                    break
                i = close + 1
            elif toks[i].text == "(":
                return None
            else:
                break
        return base

    def _lvalue_chain_end(self, toks: Sequence[Token], start: int) -> int:
        """若 toks[start:] 以无副作用的简单左值链（标识符 + `.`/`->` 成员后缀）开头，
        返回结束下标；否则 -1。

        仅用于判定“纯取地址表达式”。**不允许下标 `[...]`**：下标表达式内可能含调用/
        赋值/自增/逗号等副作用（如 `&arr[printf(...)]`），若把整个地址事件当死值删除会漏
        提升；含下标的地址一律走普通保守事件路径。也不处理调用、解引用或算术运算。
        """

        n = len(toks)
        i = start
        if i >= n:
            return -1
        if toks[i].kind == "IDENT":
            if toks[i].text in C_KEYWORDS or toks[i].text in VAR_MARKERS:
                return -1
            i += 1
        elif toks[i].text == "(":
            close = self._match_group(toks, i)
            if close < 0:
                return -1
            inner = toks[i + 1:close]
            if self._lvalue_chain_end(inner, 0) != len(inner):
                return -1
            i = close + 1
        else:
            return -1
        while i < n:
            if toks[i].text in (".", "->"):
                if i + 1 >= n or toks[i + 1].kind != "IDENT":
                    return -1
                i += 2
            else:
                break
        return i

    def _pure_address_expr(self, toks: Sequence[Token]) -> bool:
        """判断 toks 是否只是一个无副作用的取地址表达式（可带括号/类型转换），如 `&x`、
        `&s.f`、`&p->f`、`(int)&flag`、`&(x)`；`*&x`、`&x + 1`、`&x == p`、`&*p`、
        `f(&x)` 以及含下标 `[` 的 `&arr[i]`/`&arr[printf(...)]` 等返回 False。

        仅用于识别“取地址结果存入从未被读取的自动局部”的死存储（如 input7 的
        `int a = &flag;`）以及纯取地址表达式语句（`&x;`、`(void)&x;`）的死值，使这类
        不会真正交出地址的写法不被误判为跨挂起逃逸。下标/调用/解引用/赋值/自增等一律
        保守按普通事件处理，避免漏掉下标表达式内的副作用。
        """

        rest = list(toks)
        while rest:
            if rest[0].text == "(":
                close = self._match_group(rest, 0)
                if close < 0:
                    return False
                inner = rest[1:close]
                if self._group_is_type_name(inner):
                    # `(cast)` 前缀：继续看转换后的表达式（如 (int)&x / (void *)&x）
                    rest = rest[close + 1:]
                    continue
                if close == len(rest) - 1:
                    rest = inner
                    continue
                return False
            break
        if not rest or rest[0].text != "&":
            return False
        if not self._amp_is_unary(rest, 0):
            return False
        return self._lvalue_chain_end(rest, 1) == len(rest)

    # -- 挂起调用解析 ------------------------------------------------------
    def _collect_balanced_until_close(self, owner: str) -> List[Token]:
        toks: List[Token] = []
        depth = 1
        close_tok: Optional[Token] = None
        while self.pos < self.n:
            t = self.tokens[self.pos]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if t.text == "(":
                depth += 1
                toks.append(t)
                self.pos += 1
                continue
            if t.text == ")":
                depth -= 1
                if depth == 0:
                    close_tok = t
                    self.pos += 1
                    break
                toks.append(t)
                self.pos += 1
                continue
            toks.append(t)
            self.pos += 1
        if close_tok is None:
            raise self._err(
                "E3005",
                f"{owner} 的括号未闭合（跨行参数支持，但必须有配对的 ')'）",
                toks[-1] if toks else None,
            )
        return toks

    def _parse_await_call(self) -> AwaitCall:
        tok = self.peek()
        if tok is None or tok.text not in SUSPEND_KEYWORDS:
            raise self._err("E3005", "此处期望 _await / _await_static / _yield 挂起调用", tok)
        self.pos += 1

        if tok.text == "_yield":
            lp = self.peek()
            if lp is None or lp.text != "(":
                raise self._err("E3005", "_yield 必须写作 `_yield();`（空括号）", lp or tok)
            self.pos += 1
            rp = self.peek()
            if rp is None or rp.text != ")":
                raise self._err("E3005", "_yield() 不接受任何参数，必须写作 `_yield();`", rp or tok)
            self.pos += 1
            return AwaitCall("yield", tok, None, None, [], [], rp)

        if tok.text == "_await_static":
            lp = self.peek()
            if lp is None or lp.text != "(":
                raise self._err(
                    "E3005",
                    "语法：`_await_static (obj_expr) callee(args);`（静态等待不释放子对象）",
                    lp or tok,
                )
            self.pos += 1
            obj = self._collect_balanced_until_close("_await_static(obj_expr)")
            if not obj:
                raise self._err(
                    "E3005",
                    "_await_static 的 obj_expr 不能为空；例如 `_await_static(&saved_obj) get_num();`",
                    lp,
                )
            self._resolve_tokens(obj, validate_expr=True)
            callee_tok = self.peek()
            if (
                callee_tok is None
                or callee_tok.kind != "IDENT"
                or callee_tok.text in C_KEYWORDS
                or callee_tok.text in VAR_MARKERS
            ):
                raise self._err(
                    "E3005",
                    "_await_static 的 obj_expr 后必须是被调函数名（简单标识符）；"
                    "不支持函数指针/宏展开调用",
                    callee_tok or tok,
                )
            self.pos += 1
            lp2 = self.peek()
            if lp2 is None or lp2.text != "(":
                raise self._err(
                    "E3005",
                    f"_await_static 只支持简单调用；`{callee_tok.text}` 后必须有参数列表 (...)",
                    lp2 or callee_tok,
                )
            self.pos += 1
            args = self._collect_balanced_until_close("_await_static(...)")
            self._resolve_tokens(args, validate_expr=True)
            end_tok = self.tokens[self.pos - 1]
            return AwaitCall(
                "await_static", tok, callee_tok.text, callee_tok, obj, args, end_tok
            )

        # _await
        callee_tok = self.peek()
        if (
            callee_tok is None
            or callee_tok.kind != "IDENT"
            or callee_tok.text in C_KEYWORDS
            or callee_tok.text in VAR_MARKERS
        ):
            raise self._err(
                "E3005",
                "_await 后必须是被调函数名（简单标识符）；不支持函数指针/宏展开调用",
                callee_tok or tok,
            )
        self.pos += 1
        lp = self.peek()
        if lp is None or lp.text != "(":
            raise self._err(
                "E3005",
                f"_await {callee_tok.text} 后必须有参数列表 (...)；被调函数名必须是简单标识符",
                lp or callee_tok,
            )
        self.pos += 1
        args = self._collect_balanced_until_close("_await(...)")
        if args:
            self._resolve_tokens(args, validate_expr=True)
        end_tok = self.tokens[self.pos - 1]
        return AwaitCall("await", tok, callee_tok.text, callee_tok, [], args, end_tok)

    # -- 语句解析 ----------------------------------------------------------
    def _parse_paren_expr(self, what: str) -> List[Token]:
        lp = self.peek()
        if lp is None or lp.text != "(":
            raise self._err("E3004", f"{what} 后必须有 '('", lp)
        self.pos += 1
        toks: List[Token] = []
        depth = 1
        while self.pos < self.n:
            t = self.tokens[self.pos]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if t.text == "(":
                depth += 1
                toks.append(t)
                self.pos += 1
                continue
            if t.text == ")":
                depth -= 1
                if depth == 0:
                    self.pos += 1
                    break
                toks.append(t)
                self.pos += 1
                continue
            toks.append(t)
            self.pos += 1
        else:
            raise self._err("E3004", f"{what} 的括号未闭合", lp)
        if not toks:
            raise self._err("E3004", f"{what} 不能为空表达式", lp)
        for t in toks:
            if t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS:
                if self.in_clean:
                    raise self._err(
                        "E3013",
                        f"_clean 内不允许挂起关键字 {t.text!r}；_clean 必须同步执行完成",
                        t,
                    )
                raise self._err(
                    "E3005",
                    f"{what} 中不允许出现挂起关键字 {t.text!r}；请把 _await 移到独立语句/赋值中",
                    t,
                )
        self._check_assignment_lhs_call(toks)
        self._resolve_tokens(toks, validate_expr=True)
        return toks

    def _find_statement_semicolon(self) -> int:
        depth = 0
        i = self.pos
        while i < self.n:
            t = self.tokens[i]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if t.text in ("(", "[", "{"):
                depth += 1
            elif t.text in (")", "]", "}"):
                if depth == 0:
                    if t.text == "}":
                        raise self._err(
                            "E3004", "语句缺少分号 ';'（在 '}' 前未结束）", t
                        )
                    raise self._err("E3004", f"语句中出现多余的 {t.text!r}", t)
                depth -= 1
            elif t.text == ";" and depth == 0:
                return i
            i += 1
        raise self._err(
            "E3004", "语句在文件结尾处未结束（缺少分号 ';'）",
            self.tokens[-1] if self.tokens else None,
        )

    def _consume_to_semicolon(self) -> Tuple[List[Token], Token]:
        toks: List[Token] = []
        depth = 0
        while self.pos < self.n:
            t = self.tokens[self.pos]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if t.text == ";" and depth == 0:
                self.pos += 1
                return toks, t
            if t.text in ("(", "[", "{"):
                depth += 1
                toks.append(t)
                self.pos += 1
                continue
            if t.text in (")", "]", "}"):
                if depth == 0:
                    raise self._err("E3004", "语句缺少分号 ';'", t)
                depth -= 1
                toks.append(t)
                self.pos += 1
                continue
            toks.append(t)
            self.pos += 1
        raise self._err(
            "E3004", "语句在文件结尾处未结束（缺少分号 ';'）",
            self.tokens[-1] if self.tokens else None,
        )

    def _match_group(self, toks: Sequence[Token], open_idx: int) -> int:
        open_text = toks[open_idx].text
        close_text = {"(": ")", "[": "]", "{": "}"}[open_text]
        depth = 0
        for idx in range(open_idx, len(toks)):
            t = toks[idx]
            if t.text == open_text:
                depth += 1
            elif t.text == close_text:
                depth -= 1
                if depth == 0:
                    return idx
        return -1

    def _group_looks_like_type(self, toks: Sequence[Token]) -> bool:
        if not toks:
            return False
        for t in toks:
            if t.kind == "IDENT" and (t.text in _TYPEISH_KEYWORDS or t.text in C_KEYWORDS):
                return True
            if t.text == "*":
                return True
        if len(toks) == 1 and toks[0].kind == "IDENT":
            return toks[0].start not in self.resolve_map
        return False

    def _is_lvalue_tokens(self, toks: Sequence[Token]) -> bool:
        n = len(toks)
        if n == 0:
            return False
        # 顶层不允许赋值/逗号/三元/二元运算符（允许开头一元 *；成员/下标/调用括号在内部处理）
        depth = 0
        for t in toks:
            if depth == 0 and t.kind == "PUNCT":
                if (
                    t.text in _ASSIGN_OPS
                    or t.text in (",", "?", ":")
                    or t.text in ("+", "-", "/", "%", "<<", ">>", "<", ">", "<=", ">=",
                                  "==", "!=", "&&", "||", "|", "^", "&")
                ):
                    return False
            if t.text in ("(", "[", "{"):
                depth += 1
            elif t.text in (")", "]", "}"):
                depth -= 1
                if depth < 0:
                    return False
        if depth != 0:
            return False
        start = 0
        had_star = False
        while start < n and toks[start].text == "*":
            start += 1
            had_star = True
        if start >= n:
            return False
        rest = list(toks[start:])
        if rest[0].text == "(":
            close = self._match_group(rest, 0)
            if close < 0:
                return False
            if close == len(rest) - 1 and not had_star:
                return self._is_lvalue_tokens(rest[1:-1])

        pos = 0
        base_lvalue = False
        t = rest[0]
        if t.kind == "IDENT" and t.text not in C_KEYWORDS:
            pos = 1
            base_lvalue = True
        elif t.text == "(":
            close = self._match_group(rest, 0)
            if close < 0:
                return False
            inner = rest[1:close]
            pos = close + 1
            if had_star and self._group_looks_like_type(inner):
                # *(type *)expr 形态：允许转换后接一个操作数/后缀链
                if pos >= len(rest):
                    return False
                if rest[pos].text == "(":
                    pos += 1
                elif rest[pos].kind == "IDENT" and rest[pos].text not in C_KEYWORDS:
                    pos += 1
                elif rest[pos].kind in ("NUMBER", "STRING", "CHAR"):
                    pos += 1
                elif rest[pos].text == "*":
                    pos += 1
                else:
                    return False
                base_lvalue = True
            else:
                base_lvalue = self._is_lvalue_tokens(inner)
        elif t.kind in ("NUMBER", "STRING", "CHAR"):
            base_lvalue = False
            pos = 1
        else:
            return False

        while pos < len(rest):
            t = rest[pos]
            if t.text == ".":
                if pos + 1 >= len(rest) or rest[pos + 1].kind != "IDENT":
                    return False
                if not base_lvalue:
                    return False
                pos += 2
                base_lvalue = True
            elif t.text == "->":
                if pos + 1 >= len(rest) or rest[pos + 1].kind != "IDENT":
                    return False
                pos += 2
                base_lvalue = True
            elif t.text == "[":
                close = self._match_group(rest, pos)
                if close <= pos + 1:
                    return False
                pos = close + 1
                base_lvalue = True
            elif t.text == "(":
                close = self._match_group(rest, pos)
                if close < 0:
                    return False
                pos = close + 1
                base_lvalue = False
            else:
                return False
        if had_star:
            return True
        return base_lvalue

    def _raw_slice(self, toks: Sequence[Token]) -> str:
        if not toks:
            return ""
        return self.source[toks[0].start:toks[-1].end]

    def _parse_assign_await(self, toks: List[Token], semi: Token, start_pos: int) -> AssignAwaitStmt:
        """语句形如 `<lvalue> = AWAIT_CALL;`（toks 已由上层切出，不含 ';'）。"""

        def fail(message: str, tok: Optional[Token] = None) -> None:
            raise self._err(
                "E3005",
                message,
                tok or (toks[0] if toks else semi),
            )

        # 顶层深度
        top_idx: List[int] = []
        depth = 0
        for idx, t in enumerate(toks):
            if depth == 0:
                top_idx.append(idx)
            if t.text in ("(", "[", "{"):
                depth += 1
            elif t.text in (")", "]", "}"):
                depth -= 1

        suspend_positions = [
            i for i, t in enumerate(toks)
            if t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS
        ]
        if len(suspend_positions) != 1:
            fail(
                "不支持一条语句中出现多个挂起调用；请拆成多条语句。"
                "支持的挂起形态：`_await f(...);`、`lhs = _await f(...);`、`T x = _await f(...);`"
            )
        susp_idx = suspend_positions[0]
        susp_tok = toks[susp_idx]
        if susp_tok.text not in ("_await", "_await_static"):
            fail(
                "_yield() 不能作为赋值 RHS；_yield() 只能单独成句。"
                "需要接收返回值请使用 _await/_await_static",
                susp_tok,
            )
        if susp_idx not in top_idx:
            fail(
                "挂起调用必须位于赋值语句顶层 RHS，不能包在括号/子表达式中；"
                "不支持 `x = (_await f());`，请改写为 `x = _await f();`",
                susp_tok,
            )
        assign_positions = [
            i for i in top_idx if toks[i].kind == "PUNCT" and toks[i].text in _ASSIGN_OPS
        ]
        if not assign_positions:
            fail(
                "挂起调用只能单独成句、作为简单赋值 RHS 或单个声明初始化器；"
                "不支持 `_await f() + 1;`、`return _await f();`、`f(_await g());` 等位置。"
                "建议改为：`T x = _await f();` 或先 `_await f();` 再使用局部变量",
                susp_tok,
            )
        if len(assign_positions) != 1 or toks[assign_positions[0]].text != "=":
            fail(
                "不支持链式赋值/复合赋值包含挂起（如 `a = b = _await f();`、`a += _await f();`）；"
                "请先 `T tmp = _await f();`，再单独赋值/运算",
                toks[assign_positions[0]] if assign_positions else susp_tok,
            )
        eq_idx = assign_positions[0]
        if any(t.text == "," for t in toks[:eq_idx] if t in [toks[i] for i in top_idx]):
            fail("挂起赋值 LHS 不得包含顶层逗号", toks[eq_idx])
        lhs = toks[:eq_idx]
        if not lhs:
            fail("挂起赋值缺少左值", toks[eq_idx])
        if susp_idx != eq_idx + 1:
            fail(
                "挂起调用必须紧跟 '='（不能有加/括号/其他表达式包裹）；"
                "请改写为 `lhs = _await f(...);` 或 `T x = _await f(...);`",
                toks[eq_idx + 1] if eq_idx + 1 < len(toks) else susp_tok,
            )
        if not self._is_lvalue_tokens(lhs):
            fail(
                "挂起赋值 LHS 必须是简单局部、成员/下标/解引用左值（不得含顶层逗号/赋值运算符/"
                "算术表达式或函数调用结果）；请先保存到临时局部变量",
                lhs[0],
            )

        # 解析 LHS 标识符（post-await 使用），再跳过 LHS/= 解析 AWAIT_CALL。
        self._resolve_tokens(lhs, validate_expr=False)
        self.pos = start_pos + susp_idx
        call = self._parse_await_call()
        if self.pos != start_pos + len(toks):
            trailing = self.tokens[self.pos] if self.pos < self.n else None
            fail(
                "挂起调用必须是赋值 RHS 的全部内容；不支持 `x = _await f() + 1;` 或 "
                "`x = _await f(), y;` 等。建议先 `T tmp = _await f();` 再运算/赋值",
                trailing or susp_tok,
            )
        self.pos = start_pos + len(toks) + 1  # 跳过 ';'

        receiver_var: Optional[VarInfo] = None
        if len(lhs) == 1 and lhs[0].kind == "IDENT" and lhs[0].text not in C_KEYWORDS:
            var = self.resolve_map.get(lhs[0].start)
            if var is not None:
                receiver_var = var
                receiver_name = var.name
                receiver_kind = "assign_local"
            else:
                receiver_name = lhs[0].text
                receiver_kind = "assign_expr"
        else:
            receiver_name = self._raw_slice(lhs)
            receiver_kind = "assign_expr"
        step, info = self._register_step(
            call,
            receiver_name=receiver_name,
            receiver_var=receiver_var.name if receiver_var is not None else None,
            receiver_kind=receiver_kind,
        )
        return AssignAwaitStmt(
            lhs_tokens=lhs,
            call=call,
            step=step,
            step_info=info,
            receiver_var=receiver_var,
            receiver_kind=receiver_kind,
        )

    def _lhs_is_call_expression(self, lhs: Sequence[Token]) -> bool:
        """判断 LHS 是否形如函数调用/括号声明符（以 ')' 结尾且匹配 '(' 前是调用者）。"""

        if not lhs or lhs[-1].text != ")":
            return False
        depth = 0
        open_idx: Optional[int] = None
        for k in range(len(lhs) - 1, -1, -1):
            if lhs[k].text == ")":
                depth += 1
            elif lhs[k].text == "(":
                depth -= 1
                if depth == 0:
                    open_idx = k
                    break
        if open_idx is None or open_idx == 0:
            return False
        before = lhs[open_idx - 1]
        return before.kind == "IDENT" or before.text in (")", "]")

    def _check_assignment_lhs_call(self, toks: Sequence[Token]) -> None:
        """拒绝“函数调用/括号声明符形态”的赋值 LHS（未知头文件 typedef 的 fail-closed 兜底）。

        典型：`T (x) = 1;`（T 为头文件 typedef，实际是括号声明符）与 `foo() = 1;`。
        注意 `(x) = 1`、`(s.f) = 1` 这类括号左值不在此列（匹配 '(' 前无调用者）。
        """

        depth = 0
        assign_idx: Optional[int] = None
        for idx, t in enumerate(toks):
            if depth == 0 and t.kind == "PUNCT" and t.text in _ASSIGN_OPS:
                assign_idx = idx
                break
            if t.text in ("(", "[", "{"):
                depth += 1
            elif t.text in (")", "]", "}"):
                depth -= 1
        if assign_idx is None or assign_idx == 0:
            return
        lhs = toks[:assign_idx]
        if not self._lhs_is_call_expression(lhs):
            return
        raise self._err(
            "E3004",
            "赋值左值看起来是函数调用或带括号的声明符（如 `T (x) = 1;`、`foo() = 1;`）；"
            "不支持括号声明符：若 T 是 typedef（包括头文件 typedef），请改写为 `T x = 1;`；"
            "若确为函数调用结果赋值，请先把返回值存入局部变量",
            lhs[0],
        )

    def _parse_expression_statement(self) -> object:
        start_pos = self.pos
        semi_idx = self._find_statement_semicolon()
        toks = self.tokens[start_pos:semi_idx]
        semi = self.tokens[semi_idx]
        if not toks:
            self.pos = semi_idx + 1
            return EmptyStmt(semi)
        has_suspend = any(
            t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS for t in toks
        )
        if has_suspend:
            return self._parse_assign_await(toks, semi, start_pos)
        self._check_assignment_lhs_call(toks)
        self._resolve_tokens(toks, validate_expr=True)
        self.pos = semi_idx + 1
        return ExprStmt(tokens=toks, semi=semi)

    def _parse_await_statement(self) -> object:
        tok = self.peek()
        assert tok is not None
        call = self._parse_await_call()
        if tok.text == "_yield":
            nxt = self.peek()
            if nxt is None or nxt.text != ";":
                raise self._err(
                    "E3005", "_yield() 必须单独成句；不能参与表达式/赋值", nxt or tok
                )
            self.pos += 1
            step, info = self._register_step(
                call, receiver_name=None, receiver_var=None, receiver_kind=None
            )
            return YieldStmt(call=call, step=step, step_info=info)
        nxt = self.peek()
        if nxt is None or nxt.text != ";":
            raise self._err(
                "E3005",
                "挂起调用必须独占一条语句；若需接收返回值请用 `lhs = _await ...;` 或 "
                "`T x = _await ...;`；不支持 `_await f() + 1;`、`_await f(), x;` 等",
                nxt or tok,
            )
        self.pos += 1
        step, info = self._register_step(
            call, receiver_name=None, receiver_var=None, receiver_kind=None
        )
        return AwaitStmt(call=call, step=step, step_info=info)

    def _parse_decl_statement(self) -> object:
        stmt = self.parse_declaration(consume_semicolon=True, is_for_init=False, for_group=None)
        await_init = getattr(stmt, "_await_init", None)
        if await_init is None:
            return stmt
        if len(stmt.declarators) != 1:
            raise self._err(
                "E3005",
                "声明初始化挂起仅支持单声明符；请拆成多条声明，或先声明再用 `lhs = _await ...;`",
                stmt.declarators[1].name_token if len(stmt.declarators) > 1 else stmt.first_tok,
            )
        decl = stmt.declarators[0]
        var = stmt.vars[0]
        call = await_init.await_call
        assert call is not None
        step, info = self._register_step(
            call,
            receiver_name=var.name,
            receiver_var=var.name,
            receiver_kind="decl",
            declares=True,
        )
        return DeclAwaitStmt(
            specs=stmt.specs,
            declarator=decl,
            var=var,
            call=call,
            step=step,
            step_info=info,
        )

    def _parse_if(self) -> IfStmt:
        tok = self.advance()
        cond = self._parse_paren_expr("if 条件")
        then_stmt = self.parse_statement()
        self._reject_unbraced_scope_child(then_stmt)
        else_stmt = None
        if self.peek() is not None and self.peek().text == "else":
            self.pos += 1
            else_stmt = self.parse_statement()
            self._reject_unbraced_scope_child(else_stmt)
        return IfStmt(tok=tok, cond_tokens=cond, then_stmt=then_stmt, else_stmt=else_stmt)

    def _reject_unbraced_scope_child(self, stmt: object) -> None:
        """`_scope{}_clean{}` 不能直接作为 if/else/while/do/for/switch 的无花括号子语句。

        源文件同步宏展开 `if(c) do{...}while(0); {...}` 会让 clean 块脱离控制体，
        与翻译版语义不同；要求用 `{}` 包裹。LabeledStmt 包一层同样拒绝。
        """
        inner = stmt
        while isinstance(inner, LabeledStmt):
            inner = inner.stmt
        if isinstance(inner, ScopeCleanStmt):
            raise self._err(
                "E3012",
                "_scope { ... } _clean { ... } 不能直接作为 if/else/while/do/for/switch 的无花括号子语句"
                "（源文件宏展开时 clean 块会脱离控制体）；请用 { ... } 包裹整个 _scope/_clean",
                inner.scope_tok,
            )

    def _parse_loop_body(self) -> object:
        self.loop_depth += 1
        self.breakable_depth += 1
        try:
            body = self.parse_statement()
            self._reject_unbraced_scope_child(body)
            return body
        finally:
            self.loop_depth -= 1
            self.breakable_depth -= 1

    def _parse_while(self) -> WhileStmt:
        tok = self.advance()
        cond = self._parse_paren_expr("while 条件")
        body = self._parse_loop_body()
        return WhileStmt(tok=tok, cond_tokens=cond, body=body)

    def _parse_do(self) -> DoWhileStmt:
        tok = self.advance()
        body = self._parse_loop_body()
        wtok = self.peek()
        if wtok is None or wtok.text != "while":
            raise self._err("E3004", "do 语句体后必须跟 while (条件);", wtok or tok)
        self.pos += 1
        cond = self._parse_paren_expr("do-while 条件")
        self.expect_text(";", "E3004", "do-while 语句缺少分号 ';'")
        return DoWhileStmt(tok=tok, body=body, cond_tokens=cond)

    def _collect_for_segment(self, stop_texts: Tuple[str, ...]) -> List[Token]:
        toks: List[Token] = []
        depth = 0
        while self.pos < self.n:
            t = self.tokens[self.pos]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if depth == 0 and t.text in stop_texts:
                return toks
            if t.text in ("(", "[", "{"):
                depth += 1
                toks.append(t)
                self.pos += 1
                continue
            if t.text in (")", "]", "}"):
                if depth == 0:
                    raise self._err("E3004", f"for 头中出现意外的 {t.text!r}", t)
                depth -= 1
                toks.append(t)
                self.pos += 1
                continue
            toks.append(t)
            self.pos += 1
        raise self._err(
            "E3004", "for 头未闭合（缺少 ';' 或 ')'）",
            toks[-1] if toks else None,
        )

    def _parse_for(self) -> ForStmt:
        tok = self.advance()
        if self.peek() is None or self.peek().text != "(":
            raise self._err("E3004", "for 后必须有 '('", self.peek() or tok)
        self.pos += 1
        group = ForGroup(token=tok)
        self.push_scope("for")
        try:
            init: Optional[object] = None
            if self.peek() is not None and self.peek().text == ";":
                self.pos += 1
            elif self._is_decl_start():
                decl_stmt = self.parse_declaration(
                    consume_semicolon=False, is_for_init=True, for_group=group
                )
                if getattr(decl_stmt, "_await_init", None) is not None:
                    raise self._err(
                        "E3005", "for 头初始化中不支持挂起调用", decl_stmt.first_tok
                    )
                self.expect_text(";", "E3004", "for 初始化声明后缺少 ';'")
                init = decl_stmt
            else:
                init_toks = self._collect_for_segment((";", ")"))
                if not init_toks:
                    raise self._err("E3004", "for 初始化表达式为空", tok)
                for t in init_toks:
                    if t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS:
                        if self.in_clean:
                            raise self._err(
                                "E3013",
                                "_clean 内不允许挂起关键字；_clean 必须同步执行完成",
                                t,
                            )
                        raise self._err(
                            "E3005",
                            "for 头（初始化/条件/迭代）中不允许出现挂起关键字；"
                            "请把 _await 移到循环体或循环之前/之后",
                            t,
                        )
                self._check_assignment_lhs_call(init_toks)
                self._resolve_tokens(init_toks, validate_expr=True)
                semi = self.peek()
                if semi is None or semi.text != ";":
                    raise self._err("E3004", "for 初始化表达式后缺少 ';'", semi or tok)
                self.pos += 1
                init = ExprStmt(tokens=init_toks, semi=semi)

            cond_toks: Optional[List[Token]] = None
            seg = self._collect_for_segment((";", ")"))
            for t in seg:
                if t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS:
                    if self.in_clean:
                        raise self._err(
                            "E3013",
                            "_clean 内不允许挂起关键字；_clean 必须同步执行完成",
                            t,
                        )
                    raise self._err(
                        "E3005",
                        "for 条件中不允许出现挂起关键字；请改写为循环体内的独立 _await 语句",
                        t,
                    )
            if seg:
                self._check_assignment_lhs_call(seg)
                self._resolve_tokens(seg, validate_expr=True)
                cond_toks = seg
            semi = self.peek()
            if semi is None or semi.text != ";":
                raise self._err("E3004", "for 条件后缺少 ';'", semi or tok)
            self.pos += 1

            iter_toks: Optional[List[Token]] = None
            seg2 = self._collect_for_segment((")",))
            for t in seg2:
                if t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS:
                    if self.in_clean:
                        raise self._err(
                            "E3013",
                            "_clean 内不允许挂起关键字；_clean 必须同步执行完成",
                            t,
                        )
                    raise self._err(
                        "E3005",
                        "for 迭代表达式中不允许出现挂起关键字；请改写为循环体内的独立 _await 语句",
                        t,
                    )
            if seg2:
                self._check_assignment_lhs_call(seg2)
                self._resolve_tokens(seg2, validate_expr=True)
                iter_toks = seg2
            rp = self.peek()
            if rp is None or rp.text != ")":
                raise self._err("E3004", "for 头缺少 ')'", rp or tok)
            self.pos += 1

            before_count = self.suspend_count
            body = self._parse_loop_body()
            group.has_suspend = self.suspend_count > before_count
            end_tok = self.tokens[self.pos - 1] if self.pos > 0 else tok
            self.pop_scope(end_tok.end)
        except Exception:
            # 作用域栈由上层异常终止整个解析，无需回滚
            raise
        return ForStmt(
            tok=tok, init=init, cond_tokens=cond_toks, iter_tokens=iter_toks,
            body=body, for_group=group,
        )

    def _parse_switch(self) -> SwitchStmt:
        tok = self.advance()
        expr = self._parse_paren_expr("switch 表达式")
        self.next_switch_id += 1
        switch_id = self.next_switch_id
        self.switch_stack.append(switch_id)
        self.switch_clean_stack.append(len(self.clean_stack))
        self.breakable_depth += 1
        try:
            body = self.parse_statement()
            self._reject_unbraced_scope_child(body)
        finally:
            self.breakable_depth -= 1
            self.switch_stack.pop()
            self.switch_clean_stack.pop()
        return SwitchStmt(tok=tok, expr_tokens=expr, body=body, switch_id=switch_id)

    def _collect_case_expr(self) -> List[Token]:
        toks: List[Token] = []
        depth = 0
        ternary = 0
        while self.pos < self.n:
            t = self.tokens[self.pos]
            if t.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", t)
            if t.text == "...":
                raise self._err(
                    "E3004", "不支持 GNU case 范围语法（case a ... b:）；请拆成多个 case", t
                )
            if depth == 0 and t.text == ":":
                if ternary > 0:
                    ternary -= 1
                    toks.append(t)
                    self.pos += 1
                    continue
                self.pos += 1
                return toks
            if t.text in ("(", "[", "{"):
                depth += 1
            elif t.text in (")", "]", "}"):
                if depth == 0:
                    raise self._err("E3004", "case 表达式缺少 ':'", t)
                depth -= 1
            elif depth == 0 and t.text == ";":
                raise self._err("E3004", "case 表达式缺少 ':'", t)
            if depth == 0 and t.text == "?":
                ternary += 1
            toks.append(t)
            self.pos += 1
        raise self._err("E3004", "case 表达式在文件结尾处缺少 ':'", None)

    def _parse_labeled(self) -> LabeledStmt:
        tok = self.peek()
        assert tok is not None
        labels: List[Label] = []
        if tok.text == "case":
            if self.in_clean and not self.switch_stack:
                raise self._err(
                    "E3013",
                    "_clean 内的 case 必须属于 clean 内部自己的 switch（不能匹配外层 switch）",
                    tok,
                )
            if not self.switch_stack:
                raise self._err("E3010", "case 标签只能出现在 switch 语句体内", tok)
            if self.switch_clean_stack[-1] != len(self.clean_stack):
                raise self._err(
                    "E3014",
                    "case 与所属 switch 不在同一 clean 作用域层级（禁止通过 switch 跳入 _scope 体/"
                    "从 _clean 内匹配外层 switch）",
                    tok,
                )
            self.pos += 1
            value_tokens = self._collect_case_expr()
            if not value_tokens:
                raise self._err("E3004", "case 后缺少常量表达式", tok)
            for t in value_tokens:
                if t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS:
                    raise self._err("E3005", "case 标签中不允许出现挂起关键字", t)
            self._resolve_tokens(value_tokens, validate_expr=True)
            label = CaseLabel(
                tok=tok, value_tokens=value_tokens, is_default=False,
                switch_id=self.switch_stack[-1],
            )
            self.case_labels.append(label)
            labels.append(label)
        elif tok.text == "default":
            if self.in_clean and not self.switch_stack:
                raise self._err(
                    "E3013",
                    "_clean 内的 default 必须属于 clean 内部自己的 switch（不能匹配外层 switch）",
                    tok,
                )
            if not self.switch_stack:
                raise self._err("E3010", "default 标签只能出现在 switch 语句体内", tok)
            if self.switch_clean_stack[-1] != len(self.clean_stack):
                raise self._err(
                    "E3014",
                    "default 与所属 switch 不在同一 clean 作用域层级（禁止通过 switch 跳入 _scope 体/"
                    "从 _clean 内匹配外层 switch）",
                    tok,
                )
            self.pos += 1
            colon = self.peek()
            if colon is None or colon.text != ":":
                raise self._err("E3004", "default 后必须紧跟 ':'", colon or tok)
            self.pos += 1
            label = CaseLabel(
                tok=tok, value_tokens=[], is_default=True,
                switch_id=self.switch_stack[-1],
            )
            self.case_labels.append(label)
            labels.append(label)
        else:
            name_tok = tok
            if self.in_clean:
                raise self._err(
                    "E3013",
                    "_clean 内不允许定义用户标签（内联清理副本会复制函数级标签）",
                    name_tok,
                )
            if name_tok.kind != "IDENT" or name_tok.text in C_KEYWORDS:
                raise self._err("E3004", "非法标签名", name_tok)
            name = name_tok.text
            if name in CLEAN_KEYWORDS:
                raise self._err(
                    "E3008",
                    f"标签名 {name!r} 是 clean/取消保留关键字（_scope/_clean），不能使用",
                    name_tok,
                )
            if name.startswith(RESERVED_PREFIX):
                raise self._err(
                    "E3008",
                    f"用户标签 {name!r} 使用了保留前缀 {RESERVED_PREFIX!r}",
                    name_tok,
                )
            self.pos += 1
            colon = self.peek()
            if colon is None or colon.text != ":":
                raise self._err("E3004", f"标签 {name!r} 后缺少 ':'", colon or name_tok)
            self.pos += 1
            if name in self.user_labels_seen:
                raise self._err(
                    "E3010",
                    f"标签 {name!r} 重复定义（首次定义在 {self.user_labels_seen[name].line} 行）",
                    name_tok,
                )
            self.user_labels_seen[name] = name_tok
            self.user_labels_order.append(name)
            self.label_scope_stack[name] = tuple(s.id for s in self.clean_stack)
            labels.append(UserLabel(tok=name_tok, name=name))

        nxt = self.peek()
        if nxt is None:
            raise self._err("E3004", "标签后缺少语句", tok)
        if nxt.text == "}":
            inner: object = EmptyStmt(tok=nxt)
        else:
            inner = self.parse_statement()
        return LabeledStmt(labels=labels, stmt=inner)

    def _parse_return(self) -> ReturnStmt:
        tok = self.advance()
        toks, semi = self._consume_to_semicolon()
        for t in toks:
            if t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS:
                raise self._err(
                    "E3005",
                    "return 语句中不允许出现挂起关键字；请先 `T x = _await f();`，再 `return x;`",
                    t,
                )
        if toks:
            self._check_assignment_lhs_call(toks)
            self._resolve_tokens(toks, validate_expr=True)
        header = self.header
        assert header is not None
        if header.is_void_return:
            if toks:
                raise self._err(
                    "E3010", "void async 函数的 return 不能带表达式（只允许 `return;`）", tok
                )
            expr: Optional[List[Token]] = None
        else:
            if not toks:
                raise self._err(
                    "E3010",
                    f"非 void async 函数（返回类型 {header.return_type_text!r}）的 return 必须带表达式",
                    tok,
                )
            expr = toks
        self.has_user_return = True
        return ReturnStmt(tok=tok, expr_tokens=expr, semi=semi)

    def _parse_break(self) -> BreakStmt:
        tok = self.advance()
        self.expect_text(";", "E3010", "break 后缺少 ';'")
        if self.breakable_depth <= 0:
            if self.in_clean:
                raise self._err(
                    "E3013",
                    "_clean 内的 break 只能指向 clean 内部自己的循环/switch；不能跳出 _clean",
                    tok,
                )
            raise self._err("E3010", "break 只能出现在循环或 switch 语句内", tok)
        return BreakStmt(tok=tok)

    def _parse_continue(self) -> ContinueStmt:
        tok = self.advance()
        self.expect_text(";", "E3010", "continue 后缺少 ';'")
        if self.loop_depth <= 0:
            if self.in_clean:
                raise self._err(
                    "E3013",
                    "_clean 内的 continue 只能指向 clean 内部自己的循环；不能跳出 _clean",
                    tok,
                )
            raise self._err("E3010", "continue 只能出现在循环语句内（不能在 switch 内单独使用）", tok)
        return ContinueStmt(tok=tok)

    def _parse_goto(self) -> GotoStmt:
        tok = self.advance()
        target = self.peek()
        if self.in_clean:
            raise self._err("E3013", "_clean 内不允许 goto（清理必须同步完成）", tok)
        if target is not None and target.kind == "IDENT" and target.text in CLEAN_KEYWORDS:
            raise self._err(
                "E3012",
                f"goto 目标 {target.text!r} 是 clean/取消保留关键字，不能作为标签名",
                target,
            )
        if target is None or target.kind != "IDENT" or target.text in C_KEYWORDS:
            raise self._err("E3010", "goto 后必须是本函数内的标签名（简单标识符）", target or tok)
        self.pos += 1
        self.expect_text(";", "E3010", "goto 语句后缺少 ';'")
        self.goto_refs.append((target.text, target))
        self.goto_scope_stacks.append(
            (target.text, target, tuple(s.id for s in self.clean_stack))
        )
        return GotoStmt(tok=tok, label_tok=target)

    def parse_block(self) -> Block:
        lbrace = self.peek()
        if lbrace is None or lbrace.text != "{":
            raise self._err("E3004", "此处期望 '{'", lbrace)
        self.pos += 1
        self.push_scope("block")
        stmts: List[object] = []
        while True:
            tok = self.peek()
            if tok is None:
                raise self._err(
                    "E3004", "复合语句/函数体未闭合（缺少 '}'）",
                    self.tokens[-1] if self.tokens else lbrace,
                )
            if tok.kind == "PP":
                raise self._err("E3006", "async 函数体内不支持预处理指令", tok)
            if tok.text == "}":
                rbrace = self.advance()
                break
            stmts.append(self.parse_statement())
        self.pop_scope(rbrace.start)
        return Block(stmts=stmts, lbrace=lbrace, rbrace=rbrace)

    def parse_statement(self) -> object:
        tok = self.peek()
        if tok is None:
            raise self._err(
                "E3004", "语句解析到达文件结尾",
                self.tokens[-1] if self.tokens else None,
            )
        if tok.kind == "PP":
            raise self._err("E3006", "async 函数体内不支持预处理指令", tok)
        if tok.text in CLEAN_KEYWORDS:
            if self.in_clean:
                raise self._err(
                    "E3013",
                    f"_clean 内不允许嵌套/出现 {tok.text!r}（clean 必须同步完成，不能嵌套清理）",
                    tok,
                )
            if self.peek(1) is not None and self.peek(1).text == ":":
                raise self._err(
                    "E3008",
                    f"标签名 {tok.text!r} 是 clean/取消保留关键字（_scope/_clean），不能使用",
                    tok,
                )
            if tok.text == "_clean":
                raise self._err(
                    "E3012",
                    "_clean 缺少配对的 _scope { ... }；_clean 只能作为 _scope 块的配对清理块",
                    tok,
                )
            return self._parse_scope_clean()
        if tok.text == "_async":
            if self.in_clean:
                raise self._err("E3013", "_clean 内不允许 _async", tok)
            raise self._err(
                "E3001",
                "async 函数体内不允许出现 _async（不支持嵌套 async 定义/声明）；"
                "请把内层函数移到文件顶层",
                tok,
            )
        if tok.text == "{":
            return self.parse_block()
        if tok.text == ";":
            self.pos += 1
            return EmptyStmt(tok)
        if tok.text == "if":
            return self._parse_if()
        if tok.text == "while":
            return self._parse_while()
        if tok.text == "do":
            return self._parse_do()
        if tok.text == "for":
            return self._parse_for()
        if tok.text == "switch":
            return self._parse_switch()
        if tok.text == "return":
            if self.in_clean:
                raise self._err("E3013", "_clean 内不允许 return（清理必须同步完成）", tok)
            return self._parse_return()
        if tok.text == "break":
            return self._parse_break()
        if tok.text == "continue":
            return self._parse_continue()
        if tok.text == "goto":
            if self.in_clean:
                raise self._err("E3013", "_clean 内不允许 goto（清理必须同步完成）", tok)
            return self._parse_goto()
        if tok.text in ("case", "default"):
            return self._parse_labeled()
        if tok.text in ("_await", "_await_static", "_yield"):
            if self.in_clean:
                raise self._err(
                    "E3013",
                    f"_clean 内不允许挂起关键字 {tok.text!r}；_clean 必须同步执行完成",
                    tok,
                )
            return self._parse_await_statement()
        if tok.text == "else":
            raise self._err("E3004", "else 没有对应的 if", tok)
        if tok.text in UNSUPPORTED_BODY_KEYWORDS:
            raise self._err(
                "E3004",
                f"async 函数体内不支持 {tok.text!r}（_Generic/_Pragma/_Static_assert/"
                "inline asm/typeof/属性等）",
                tok,
            )
        if tok.kind == "IDENT" and tok.text not in C_KEYWORDS:
            nxt = self.peek(1)
            if nxt is not None and nxt.text == ":":
                if self.in_clean:
                    raise self._err(
                        "E3013",
                        "_clean 内不允许定义用户标签（内联清理副本会复制函数级标签）",
                        tok,
                    )
                return self._parse_labeled()
            if self._is_decl_start():
                return self._parse_decl_statement()
            return self._parse_expression_statement()
        if tok.text in _DECL_START_KEYWORDS:
            return self._parse_decl_statement()
        if tok.kind == "IDENT" and tok.text in C_KEYWORDS:
            if tok.text == "_var_local" or tok.text == "_var_frame":
                return self._parse_decl_statement()
            if tok.text in _UNSUPPORTED_DECL_KEYWORDS:
                raise self._err("E3004", f"async 函数体内不支持 {tok.text!r}", tok)
            return self._parse_expression_statement()
        return self._parse_expression_statement()

    def _parse_scope_clean(self) -> ScopeCleanStmt:
        """解析 `_scope <Block> _clean <Block>`（仅 async 函数体内）。"""

        scope_tok = self.advance()
        nxt = self.peek()
        if nxt is None or nxt.text != "{":
            raise self._err(
                "E3012",
                "_scope 后必须紧跟带花括号的 { ... } 块（不接受无花括号、分号或表达式）",
                nxt or scope_tok,
            )
        if self.next_clean_id + 1 > MAX_CLEAN_SCOPES:
            raise self._err(
                "E3015",
                f"clean scope 数量超过上限 {MAX_CLEAN_SCOPES}（0x7FFF）；无法用 15 位 clean id 表示",
                scope_tok,
            )
        parent = self.clean_stack[-1] if self.clean_stack else None
        parent_id = parent.id if parent is not None else 0
        child_idx = self.clean_child_counts.get(parent_id, 0) + 1
        self.clean_child_counts[parent_id] = child_idx
        self.next_clean_id += 1
        scope_id = self.next_clean_id
        path = f"{parent.path}_{child_idx}" if parent is not None else str(child_idx)
        func_name = self.header.name if self.header is not None else "?"
        info = CleanScopeInfo(
            id=scope_id,
            path=path,
            label=f"_ctxgen_clean_{func_name}_{path}",
            line=scope_tok.line,
            column=scope_tok.column,
            parent_id=parent_id,
        )
        self.clean_scopes.append(info)
        self.clean_stack.append(info)
        try:
            body = self.parse_block()
            # 取消安全：scope body 子树（含嵌套 scope）内任一 sus 挂起 => 该 scope 可能在
            # 挂起期间被取消，其 clean 由新 callback 在栈失效后执行。
            info.has_suspend = any(
                t.kind == "IDENT" and t.text in SUSPEND_KEYWORDS
                for t in self.tokens
                if body.lbrace.start < t.start < body.rbrace.start
            )
            cnext = self.peek()
            if cnext is None or cnext.text != "_clean":
                raise self._err(
                    "E3012",
                    "_scope { ... } 后必须紧跟配对的 `_clean { ... }`（两者之间不得有分号/普通语句）",
                    cnext or body.rbrace,
                )
            clean_tok = self.advance()
            bnext = self.peek()
            if bnext is None or bnext.text != "{":
                raise self._err(
                    "E3012",
                    "_clean 后必须紧跟带花括号的 { ... } 块",
                    bnext or clean_tok,
                )
            saved = (self.in_clean, self.breakable_depth, self.loop_depth)
            self.in_clean += 1
            self.breakable_depth = 0
            self.loop_depth = 0
            try:
                clean_body = self.parse_block()
            finally:
                self.in_clean, self.breakable_depth, self.loop_depth = saved
            self.clean_ranges[info.id] = (
                clean_body.lbrace.start, clean_body.rbrace.start,
            )
        finally:
            self.clean_stack.pop()
        return ScopeCleanStmt(
            scope_tok=scope_tok,
            body=body,
            clean_tok=clean_tok,
            clean_body=clean_body,
            scope=info,
        )

    def _validate_control_flow(self) -> None:
        for name, tok, scope_ids in self.goto_scope_stacks:
            if name not in self.user_labels_seen:
                raise self._err(
                    "E3010",
                    f"goto 目标标签 {name!r} 在本函数内不存在（标签作用域为整个函数）",
                    tok,
                )
            target_ids = self.label_scope_stack.get(name, ())
            if len(target_ids) > len(scope_ids) or scope_ids[:len(target_ids)] != target_ids:
                raise self._err(
                    "E3014",
                    f"goto {name!r} 会进入/跨入 _scope 或 _clean 作用域；只允许同层跳转或离开"
                    "（目标作用域栈必须是当前作用域栈的前缀）",
                    tok,
                )


# ============================================================================
# 8. CFG、后向活跃性、变量提升与 `_var_local` 安全校验
# ============================================================================

@dataclass
class CfgNode:
    kind: str
    uses: Set[str] = field(default_factory=set)
    defs: Set[str] = field(default_factory=set)
    escapes: Set[str] = field(default_factory=set)
    succ: List[int] = field(default_factory=list)


@dataclass
class FunctionAnalysis:
    plan: FunctionPlan
    promoted_vars: List[VarInfo]
    safe_locals: List[str]
    address_escaped: List[str]
    cfg_nodes: List[CfgNode]
    live_in: List[Set[str]]
    post_nodes: Dict[int, int]


class _CfgBuilder:
    """为一个 async 函数构造 CFG（保守过近似；挂起点拆为 pre/post）。"""

    def __init__(self, parser: FunctionParser, tracked: Set[str]):
        self.fp = parser
        self.tracked = tracked
        self.nodes: List[CfgNode] = []
        self.label_nodes: Dict[int, int] = {}
        self.user_label_nodes: Dict[str, int] = {}
        self.case_nodes: Dict[int, List[int]] = {}
        self.case_uses: Dict[int, Set[str]] = {}
        self.case_escapes: Dict[int, Set[str]] = {}
        self.post_nodes: Dict[int, int] = {}
        # 纯取地址表达式存入“从未被读取的自动局部”的死存储候选：
        # (节点下标, 目标变量名, 该初始化的逃逸事件集合)。CFG 构图后若目标确实未被读取，
        # 则从该节点 escapes 中剔除，避免 input7 的 `int a = &flag;` 误当跨挂起逃逸。
        self.dead_address_stores: List[Tuple[int, str, Set[str]]] = []
        self.break_stack: List[int] = []
        self.continue_stack: List[int] = []
        self.end_node = self.new_node("end")

    def new_node(self, kind: str, uses: Optional[Set[str]] = None,
                 defs: Optional[Set[str]] = None, succ: Optional[List[int]] = None,
                 escapes: Optional[Set[str]] = None) -> int:
        node = CfgNode(kind=kind, uses=set(uses or ()), defs=set(defs or ()),
                       escapes=set(escapes or ()), succ=list(succ or ()))
        self.nodes.append(node)
        return len(self.nodes) - 1

    # -- 使用提取 ----------------------------------------------------------
    def token_uses(self, toks: Optional[Sequence[Token]]) -> Set[str]:
        result: Set[str] = set()
        if not toks:
            return result
        for t in toks:
            var = self.fp.resolve_map.get(t.start)
            if var is not None and var.name in self.tracked:
                result.add(var.name)
        return result

    def escape_names(self, toks: Optional[Sequence[Token]]) -> Set[str]:
        """表达式 token 中可能发生的地址逃逸事件变量集合（仅已跟踪变量）。"""

        if not toks:
            return set()
        names: Set[str] = set()
        for name in self.fp.escape_events(toks):
            if name in self.tracked:
                names.add(name)
        return names

    def simple_assignment_parts(
        self, toks: Sequence[Token]
    ) -> Optional[Tuple[VarInfo, List[Token]]]:
        """若表达式是简单赋值 `lhs = rhs` 且 lhs 为自动局部变量，返回 (变量, rhs tokens)。"""

        if not toks:
            return None
        depth = 0
        eq_idx = -1
        eq_count = 0
        for idx, t in enumerate(toks):
            if depth == 0 and t.kind == "PUNCT" and t.text in _ASSIGN_OPS:
                if t.text != "=":
                    return None
                eq_count += 1
                eq_idx = idx
            if t.text in ("(", "[", "{"):
                depth += 1
            elif t.text in (")", "]", "}"):
                depth -= 1
        if eq_count != 1:
            return None
        lhs = toks[:eq_idx]
        if len(lhs) != 1 or lhs[0].kind != "IDENT":
            return None
        var = self.fp.resolve_map.get(lhs[0].start)
        if (
            var is None
            or var.name not in self.tracked
            or var.is_param
            or var.storage != "auto"
        ):
            return None
        return var, list(toks[eq_idx + 1:])

    def _expr_uses_defs(self, toks: Sequence[Token]) -> Tuple[Set[str], Set[str]]:
        """返回 (uses, defs)：仅当整条表达式是简单局部纯赋值 `x = rhs` 时识别 def。"""

        uses_all = self.token_uses(toks)
        if not toks:
            return uses_all, set()
        depth = 0
        top: List[Tuple[int, Token]] = []
        for idx, t in enumerate(toks):
            if depth == 0:
                top.append((idx, t))
            if t.text in ("(", "[", "{"):
                depth += 1
            elif t.text in (")", "]", "}"):
                depth -= 1
        if any(t.text == "," for _i, t in top):
            return uses_all, set()
        assign_top = [(i, t) for i, t in top if t.kind == "PUNCT" and t.text in _ASSIGN_OPS]
        if len(assign_top) != 1 or assign_top[0][1].text != "=":
            return uses_all, set()
        eq_idx = assign_top[0][0]
        lhs = toks[:eq_idx]
        rhs = toks[eq_idx + 1:]
        if len(lhs) == 1 and lhs[0].kind == "IDENT":
            var = self.fp.resolve_map.get(lhs[0].start)
            if var is not None and var.name in self.tracked:
                return self.token_uses(rhs), {var.name}
        return uses_all, set()

    # -- 标签预分配 --------------------------------------------------------
    def prepare(self, stmt: object) -> None:
        if isinstance(stmt, Block):
            for s in stmt.stmts:
                self.prepare(s)
        elif isinstance(stmt, LabeledStmt):
            for label in stmt.labels:
                if isinstance(label, CaseLabel):
                    uses = self.token_uses(label.value_tokens)
                    escapes = self.escape_names(label.value_tokens)
                    nid = self.new_node("case", uses=uses, escapes=escapes)
                    self.case_nodes.setdefault(label.switch_id, []).append(nid)
                    self.case_uses.setdefault(label.switch_id, set()).update(uses)
                    self.case_escapes.setdefault(label.switch_id, set()).update(escapes)
                else:
                    nid = self.new_node("label")
                    assert isinstance(label, UserLabel)
                    self.user_label_nodes[label.name] = nid
                self.label_nodes[id(label)] = nid
            self.prepare(stmt.stmt)
        elif isinstance(stmt, IfStmt):
            self.prepare(stmt.then_stmt)
            if stmt.else_stmt is not None:
                self.prepare(stmt.else_stmt)
        elif isinstance(stmt, WhileStmt):
            self.prepare(stmt.body)
        elif isinstance(stmt, DoWhileStmt):
            self.prepare(stmt.body)
        elif isinstance(stmt, ForStmt):
            if stmt.init is not None:
                self.prepare(stmt.init)
            self.prepare(stmt.body)
        elif isinstance(stmt, SwitchStmt):
            self.prepare(stmt.body)
        elif isinstance(stmt, ScopeCleanStmt):
            self.prepare(stmt.body)
            self.prepare(stmt.clean_body)
        elif isinstance(stmt, Block):
            for s in stmt.stmts:
                self.prepare(s)

    # -- 语句构图 ----------------------------------------------------------
    def build_stmt(self, stmt: object, after: int) -> int:
        if isinstance(stmt, Block):
            cur = after
            for s in reversed(stmt.stmts):
                cur = self.build_stmt(s, cur)
            return cur
        if isinstance(stmt, EmptyStmt):
            return after
        if isinstance(stmt, ScopeCleanStmt):
            # 正常路径：先执行 scope body，fallthrough 后执行 clean body，再继续 after。
            # 取消路径由各 post 的 escaped/强制提升与 clean 状态机单独处理；提前 return/
            # break/continue/goto 的正常路径清理由发射器内联（liveness 仍遍历 body+clean）。
            clean_entry = self.build_stmt(stmt.clean_body, after)
            return self.build_stmt(stmt.body, clean_entry)
        if isinstance(stmt, ExprStmt):
            if self.fp._pure_address_expr(stmt.tokens):
                # 纯取地址表达式语句的值被丢弃（`&x;`、`(void)&x;`、`&s.f;` 等）：
                # 不算地址逃逸事件；`.` 成员链只计算地址、不读取对象值，不记活跃性使用；
                # `->` 链需读取根指针的值，保守保留其活跃性使用（但地址仍不逃逸）。
                uses = (
                    self.token_uses(stmt.tokens)
                    if any(t.text == "->" for t in stmt.tokens)
                    else set()
                )
                defs: Set[str] = set()
                escapes: Set[str] = set()
            else:
                uses, defs = self._expr_uses_defs(stmt.tokens)
                escapes = self.escape_names(stmt.tokens)
            node_id = self.new_node("expr", uses=uses, defs=defs, succ=[after], escapes=escapes)
            parts = self.simple_assignment_parts(stmt.tokens)
            if parts is not None and escapes:
                lhs_var, rhs_tokens = parts
                if self.fp._pure_address_expr(rhs_tokens):
                    self.dead_address_stores.append((node_id, lhs_var.name, set(escapes)))
            return node_id
        if isinstance(stmt, DeclStmt):
            cur = after
            for decl, var in reversed(list(zip(stmt.declarators, stmt.vars))):
                uses: Set[str] = set()
                escapes: Set[str] = set()
                if decl.initializer is not None and decl.initializer.kind in ("expr", "brace"):
                    uses = self.token_uses(decl.initializer.tokens)
                    escapes = self.escape_names(decl.initializer.tokens)
                defs = {var.name} if var.name in self.tracked else set()
                node_id = self.new_node("decl", uses=uses, defs=defs, succ=[cur], escapes=escapes)
                if (
                    decl.initializer is not None
                    and decl.initializer.kind == "expr"
                    and var.storage == "auto"
                    and not var.is_param
                    and not var.is_array
                    and escapes
                    and self.fp._pure_address_expr(decl.initializer.tokens)
                ):
                    self.dead_address_stores.append((node_id, var.name, set(escapes)))
                cur = node_id
            return cur
        if isinstance(stmt, (AwaitStmt, YieldStmt)):
            call = stmt.call
            pre_uses = self.token_uses(call.obj_tokens) | self.token_uses(call.args_tokens)
            pre_escapes = self.escape_names(call.obj_tokens) | self.escape_names(call.args_tokens)
            post = self.new_node("post_await", succ=[after])
            pre = self.new_node("pre_await", uses=pre_uses, succ=[post], escapes=pre_escapes)
            self.post_nodes[stmt.step] = post
            return pre
        if isinstance(stmt, DeclAwaitStmt):
            call = stmt.call
            pre_uses = self.token_uses(call.obj_tokens) | self.token_uses(call.args_tokens)
            pre_escapes = self.escape_names(call.obj_tokens) | self.escape_names(call.args_tokens)
            post_defs = {stmt.var.name} if stmt.var.name in self.tracked else set()
            post = self.new_node("post_decl_await", defs=post_defs, succ=[after])
            pre = self.new_node("pre_decl_await", uses=pre_uses, succ=[post], escapes=pre_escapes)
            self.post_nodes[stmt.step] = post
            return pre
        if isinstance(stmt, AssignAwaitStmt):
            call = stmt.call
            pre_uses = self.token_uses(call.obj_tokens) | self.token_uses(call.args_tokens)
            pre_escapes = self.escape_names(call.obj_tokens) | self.escape_names(call.args_tokens)
            post_uses: Set[str] = set()
            post_defs: Set[str] = set()
            post_escapes: Set[str] = set()
            if stmt.receiver_kind == "assign_local" and stmt.receiver_var is not None:
                if stmt.receiver_var.name in self.tracked:
                    post_defs.add(stmt.receiver_var.name)
            else:
                post_uses = self.token_uses(stmt.lhs_tokens)
                # LHS（如数组元素/成员）在恢复后求值，其数组退化/地址事件属于 post 节点。
                post_escapes = self.escape_names(stmt.lhs_tokens)
            post = self.new_node(
                "post_assign_await", uses=post_uses, defs=post_defs,
                succ=[after], escapes=post_escapes,
            )
            pre = self.new_node("pre_assign_await", uses=pre_uses, succ=[post], escapes=pre_escapes)
            self.post_nodes[stmt.step] = post
            return pre
        if isinstance(stmt, LabeledStmt):
            label_ids = [self.label_nodes[id(lbl)] for lbl in stmt.labels]
            cur = self.build_stmt(stmt.stmt, after)
            for nid in reversed(label_ids):
                self.nodes[nid].succ.append(cur)
                cur = nid
            return cur
        if isinstance(stmt, IfStmt):
            cond = self.new_node(
                "if_cond", uses=self.token_uses(stmt.cond_tokens),
                escapes=self.escape_names(stmt.cond_tokens),
            )
            then_entry = self.build_stmt(stmt.then_stmt, after)
            else_entry = self.build_stmt(stmt.else_stmt, after) if stmt.else_stmt is not None else after
            self.nodes[cond].succ = [then_entry, else_entry]
            return cond
        if isinstance(stmt, WhileStmt):
            cond = self.new_node(
                "while_cond", uses=self.token_uses(stmt.cond_tokens),
                escapes=self.escape_names(stmt.cond_tokens),
            )
            self.break_stack.append(after)
            self.continue_stack.append(cond)
            try:
                body_entry = self.build_stmt(stmt.body, cond)
            finally:
                self.break_stack.pop()
                self.continue_stack.pop()
            # 保守：即使条件是常量真，也连一条退出边（只多不少）
            self.nodes[cond].succ = [body_entry, after]
            return cond
        if isinstance(stmt, DoWhileStmt):
            cond = self.new_node(
                "do_cond", uses=self.token_uses(stmt.cond_tokens),
                escapes=self.escape_names(stmt.cond_tokens),
            )
            self.break_stack.append(after)
            self.continue_stack.append(cond)
            try:
                body_entry = self.build_stmt(stmt.body, cond)
            finally:
                self.break_stack.pop()
                self.continue_stack.pop()
            self.nodes[cond].succ = [body_entry, after]
            return body_entry
        if isinstance(stmt, ForStmt):
            cond = self.new_node(
                "for_cond", uses=self.token_uses(stmt.cond_tokens),
                escapes=self.escape_names(stmt.cond_tokens),
            )
            if stmt.iter_tokens:
                iter_node = self.new_node(
                    "for_iter", uses=self.token_uses(stmt.iter_tokens), succ=[cond],
                    escapes=self.escape_names(stmt.iter_tokens),
                )
            else:
                iter_node = cond
            self.break_stack.append(after)
            self.continue_stack.append(iter_node)
            try:
                body_entry = self.build_stmt(stmt.body, iter_node)
            finally:
                self.break_stack.pop()
                self.continue_stack.pop()
            self.nodes[cond].succ = [body_entry, after]
            if stmt.init is None:
                return cond
            return self.build_stmt(stmt.init, cond)
        if isinstance(stmt, SwitchStmt):
            entry_uses = self.token_uses(stmt.expr_tokens) | self.case_uses.get(stmt.switch_id, set())
            entry_escapes = (
                self.escape_names(stmt.expr_tokens)
                | self.case_escapes.get(stmt.switch_id, set())
            )
            entry = self.new_node("switch", uses=entry_uses, escapes=entry_escapes)
            self.break_stack.append(after)
            try:
                body_entry = self.build_stmt(stmt.body, after)
            finally:
                self.break_stack.pop()
            succ: List[int] = []
            for target in [body_entry, after] + self.case_nodes.get(stmt.switch_id, []):
                if target not in succ:
                    succ.append(target)
            self.nodes[entry].succ = succ
            return entry
        if isinstance(stmt, ReturnStmt):
            uses = self.token_uses(stmt.expr_tokens) if stmt.expr_tokens else set()
            escapes = self.escape_names(stmt.expr_tokens) if stmt.expr_tokens else set()
            return self.new_node("return", uses=uses, succ=[self.end_node], escapes=escapes)
        if isinstance(stmt, BreakStmt):
            if not self.break_stack:
                raise _make_error(
                    self.fp.filename, "E3010", "break 只能出现在循环或 switch 内", stmt.tok
                )
            return self.new_node("break", succ=[self.break_stack[-1]])
        if isinstance(stmt, ContinueStmt):
            if not self.continue_stack:
                raise _make_error(
                    self.fp.filename, "E3010", "continue 只能出现在循环内", stmt.tok
                )
            return self.new_node("continue", succ=[self.continue_stack[-1]])
        if isinstance(stmt, GotoStmt):
            target = self.user_label_nodes.get(stmt.label_tok.text)
            if target is None:
                raise _make_error(
                    self.fp.filename, "E3010",
                    f"goto 目标标签 {stmt.label_tok.text!r} 不存在", stmt.label_tok
                )
            return self.new_node("goto", succ=[target])
        raise RuntimeError(f"内部错误：未知语句节点 {type(stmt).__name__}")

    def build(self, body: Block) -> int:
        self.prepare(body)
        return self.build_stmt(body, self.end_node)


def _liveness(nodes: Sequence[CfgNode]) -> Tuple[List[Set[str]], List[Set[str]]]:
    live_in: List[Set[str]] = [set() for _ in nodes]
    live_out: List[Set[str]] = [set() for _ in nodes]
    changed = True
    while changed:
        changed = False
        for i in range(len(nodes) - 1, -1, -1):
            node = nodes[i]
            out: Set[str] = set()
            for s in node.succ:
                out |= live_in[s]
            inp = set(node.uses) | (out - node.defs)
            if inp != live_in[i] or out != live_out[i]:
                live_in[i] = inp
                live_out[i] = out
                changed = True
    return live_in, live_out


def _escape_forward(
    nodes: Sequence[CfgNode],
) -> Tuple[List[Set[str]], List[Set[str]]]:
    """CFG 前向 may 地址逃逸分析：`escaped_out[n] = escaped_in[n] ∪ escapes[n]`。

    沿 succ 传播到不动点，循环回边/goto/分支自然覆盖；`escaped_in[post]` 即“恢复前
    地址可能已逃逸”的变量集合。节点/边只多不少，保守过近似。
    """

    escaped_in: List[Set[str]] = [set() for _ in nodes]
    escaped_out: List[Set[str]] = [set() for _ in nodes]
    changed = True
    while changed:
        changed = False
        for i, node in enumerate(nodes):
            out: Set[str] = set(escaped_in[i]) | node.escapes
            if out != escaped_out[i]:
                escaped_out[i] = out
                changed = True
            for s in node.succ:
                if not out <= escaped_in[s]:
                    escaped_in[s] |= out
                    changed = True
    return escaped_in, escaped_out


def analyze_function(parsed: ParsedFunction) -> FunctionAnalysis:
    """构建 CFG/活跃性，决定提升集合，校验 `_var_local`，产出 FunctionPlan。"""

    fp = parsed.parser
    header = parsed.header
    filename = fp.filename

    locals_order = fp.locals_order
    tracked: Set[str] = {p.name for p in fp.params}
    for var in locals_order:
        if var.storage == "auto":
            tracked.add(var.name)

    builder = _CfgBuilder(fp, tracked)
    try:
        builder.build(parsed.body)
    except TranslationError:
        raise
    except Exception as exc:  # 内部错误按 fail-closed 处理
        raise _make_error(
            filename, "E4001", f"CFG 构建内部错误: {exc!r}",
            header.async_tok,
        )

    nodes = builder.nodes
    # 纯取地址表达式存入从未被读取的自动局部（死存储）：地址不可能参与后续运算/跨挂起，
    # 从该节点 escapes 中剔除（目标只要在任意位置被读取就保留，保守处理）。
    read_names: Set[str] = set()
    for node in nodes:
        read_names |= node.uses
    for node_id, target, esc in builder.dead_address_stores:
        if target not in read_names:
            nodes[node_id].escapes -= esc
    live_in, _live_out = _liveness(nodes)
    escaped_in, _escaped_out = _escape_forward(nodes)
    post_live: Dict[int, Set[str]] = {}
    for step, node_id in builder.post_nodes.items():
        post_live[step] = live_in[node_id]
    all_post_live: Set[str] = set()
    for s in post_live.values():
        all_post_live |= s

    # 挂起点处仍在词法作用域内、且恢复前地址可能已逃逸的变量（按 step 对应 _await token）。
    var_by_name: Dict[str, VarInfo] = {v.name: v for v in locals_order}
    post_escaped: Set[str] = set()
    for step, node_id in builder.post_nodes.items():
        if step < 1 or step > len(fp.suspend_tokens):
            continue
        susp_tok = fp.suspend_tokens[step - 1]
        for name in escaped_in[node_id]:
            var = var_by_name.get(name)
            if var is None:
                continue
            if var.scope_start <= susp_tok.start < var.scope_end:
                post_escaped.add(name)

    # `_clean` 变量安全（task-16）：scope body 子树含挂起时，clean 可能在栈失效后由新
    # callback 执行；clean 中引用的、入口可见的 auto 局部必须强制提升，`_var_local` 拒绝。
    clean_forced_by_scope: Dict[int, Set[str]] = {}
    clean_forced_all: Set[str] = set()
    clean_varlocal_scopes: Dict[str, List[int]] = {}
    for scope in fp.clean_scopes:
        scope.forced_promoted = []
        if not scope.has_suspend:
            continue
        rng = fp.clean_ranges.get(scope.id)
        if rng is None:
            continue
        clean_lo, clean_hi = rng
        forced: Set[str] = set()
        for tok in fp.tokens:
            if not (clean_lo < tok.start < clean_hi):
                continue
            var = fp.resolve_map.get(tok.start)
            if var is None or var.storage != "auto" or var.is_param:
                continue
            # 只考虑在 clean 块入口已可见的变量（声明在 clean `{` 之前且作用域覆盖 clean）；
            # clean 内声明的局部 / 更内层块已结束的变量不需要也不能强制提升。
            if not (var.scope_start <= clean_lo < var.scope_end):
                continue
            if var.marker == "_var_local":
                clean_varlocal_scopes.setdefault(var.name, []).append(scope.id)
                continue
            forced.add(var.name)
        clean_forced_by_scope[scope.id] = forced
        clean_forced_all |= forced

    diags: List[Diagnostic] = []
    safe_locals: List[str] = []
    address_escaped: List[str] = []

    # for-init 组：作用域内含挂起或存在 _var_frame 时必须整体提升
    seen_groups: Set[int] = set()
    for var in locals_order:
        grp = var.for_group
        if grp is None or id(grp) in seen_groups:
            continue
        seen_groups.add(id(grp))
        grp.must_promote = grp.has_suspend or any(
            v.marker == "_var_frame" for v in grp.vars
        )
        if grp.must_promote:
            for v in grp.vars:
                if v.storage in ("static", "extern"):
                    diags.append(Diagnostic(
                        "E3009",
                        f"for 初始化变量 {v.name!r} 使用 {v.storage}，但该 for 作用域内含挂起/"
                        "_var_frame，所有 for-init 自动变量必须提升入帧；请把 static/extern 声明移出 for 头",
                        filename, v.token.line, v.token.column,
                    ))

    for var in locals_order:
        if var.storage in ("static", "extern"):
            continue
        in_post = var.name in all_post_live
        esc_cond = var.name in post_escaped
        grp_req = var.for_group is not None and var.for_group.must_promote
        if esc_cond:
            address_escaped.append(var.name)
        if var.marker == "_var_local":
            reasons: List[str] = []
            if in_post:
                reasons.append("恢复后仍需要其值（位于某个挂起 post 节点的 live-in）")
            if esc_cond:
                if var.is_array:
                    reasons.append(
                        "数组的地址在某个挂起之前发生退化/取元素，且词法作用域覆盖该挂起点"
                        "（地址可能逃逸到恢复之后）"
                    )
                else:
                    reasons.append(
                        "取地址（一元 & 的基对象）发生在某个挂起之前且词法作用域覆盖该挂起点"
                        "（地址可能逃逸到恢复之后）"
                    )
            if grp_req:
                reasons.append("所在 for 的初始化变量因 for 作用域含挂起/_var_frame 必须全部提升")
            if var.self_await_ref:
                reasons.append("声明初始化挂起时在实参/obj_expr 中引用了正在声明的变量")
            if var.name in clean_varlocal_scopes:
                ids = ", ".join(str(i) for i in clean_varlocal_scopes[var.name])
                reasons.append(
                    f"在可取消的 _clean（scope id {ids}）中被引用；scope body 含挂起，"
                    "取消时栈变量已失效，不能使用 _var_local"
                )
            if reasons:
                diags.append(Diagnostic(
                    "E3007",
                    f"_var_local {var.name!r} 安全性校验失败：" + "；".join(reasons) +
                    "。请改用不带 _var_local 的自动变量（自动提升入帧）、_var_frame，"
                    "或缩短变量作用域/取消取地址",
                    filename, var.token.line, var.token.column,
                ))
            else:
                safe_locals.append(var.name)
            continue

        promote = False
        if var.marker == "_var_frame":
            promote = True
        if in_post:
            promote = True
        if esc_cond:
            promote = True
        if grp_req:
            promote = True
        if var.self_await_ref:
            promote = True
        if var.name in clean_forced_all:
            promote = True
        var.promoted = promote

    for scope in fp.clean_scopes:
        forced = clean_forced_by_scope.get(scope.id)
        if forced:
            scope.forced_promoted = [v.name for v in locals_order if v.name in forced]

    # 提升数组不得带任何初始化器
    for var in locals_order:
        if not var.promoted or not var.is_array:
            continue
        decl = var.declarator
        if decl is not None and decl.initializer is not None:
            kind = decl.initializer.kind
            if kind == "await":
                continue  # 已在解析阶段拒绝（E3005）
            diags.append(Diagnostic(
                "E3011",
                f"提升的数组变量 {var.name!r} 不支持初始化器（{kind}）；"
                + (
                    "（因 _clean 在可取消挂起后读取而被强制提升）"
                    if var.name in clean_forced_all else ""
                )
                + "请去掉初始化器后在使用前逐个元素赋值，或改为未提升的栈数组（避免跨挂起/取地址）",
                filename, var.token.line, var.token.column,
            ))

    if diags:
        diags.sort(key=lambda d: (d.line, d.column, d.code))
        raise TranslationError(diags)

    promoted_vars = [v for v in locals_order if v.promoted]
    param_fields: List[str] = []
    for p in fp.params:
        assert p.specs is not None and p.declarator is not None
        param_fields.append(_field_decl_text(p.specs, p.declarator) + ";")
    local_fields: List[str] = []
    for var in promoted_vars:
        assert var.specs is not None and var.declarator is not None
        local_fields.append(_field_decl_text(var.specs, var.declarator) + ";")
    # 约定：frame_fields 仅包含参数与提升局部变量字段（_coretval_ 是返回字段，另行生成）。
    frame_fields = param_fields + local_fields

    plan = FunctionPlan(
        name=header.name,
        line=header.async_tok.line,
        column=header.async_tok.column,
        end_line=header.end_line,
        return_type=header.return_type_text,
        parameters=[p.name for p in fp.params],
        promoted=[v.name for v in promoted_vars],
        frame_fields=frame_fields,
        steps=list(fp.steps),
        suspension_count=fp.suspend_count,
        liveness_safe_locals=list(safe_locals),
        used_conservative_analysis=True,
        user_labels=list(fp.user_labels_order),
        address_escaped=list(address_escaped),
        all_locals=[v.name for v in locals_order],
        clean_scopes=list(fp.clean_scopes),
    )
    return FunctionAnalysis(
        plan=plan,
        promoted_vars=promoted_vars,
        safe_locals=safe_locals,
        address_escaped=address_escaped,
        cfg_nodes=nodes,
        live_in=live_in,
        post_nodes=dict(builder.post_nodes),
    )


# ============================================================================
# 9. 代码生成（状态机 + wrapper）
# ============================================================================

def _stmt_first_tok(stmt: object) -> Optional[Token]:
    if isinstance(stmt, Block):
        return stmt.lbrace
    if isinstance(stmt, EmptyStmt):
        return stmt.tok
    if isinstance(stmt, ExprStmt):
        return stmt.tokens[0] if stmt.tokens else stmt.semi
    if isinstance(stmt, DeclStmt):
        return stmt.first_tok
    if isinstance(stmt, (AwaitStmt, YieldStmt)):
        return stmt.call.tok
    if isinstance(stmt, AssignAwaitStmt):
        return stmt.lhs_tokens[0] if stmt.lhs_tokens else stmt.call.tok
    if isinstance(stmt, DeclAwaitStmt):
        return stmt.call.tok
    if isinstance(stmt, (IfStmt, WhileStmt, DoWhileStmt, ForStmt, SwitchStmt,
                         BreakStmt, ContinueStmt, GotoStmt, ReturnStmt)):
        return stmt.tok
    if isinstance(stmt, ScopeCleanStmt):
        return stmt.scope_tok
    if isinstance(stmt, LabeledStmt):
        return stmt.labels[0].tok if stmt.labels else None
    return None


def _declarator_text_original(decl: Declarator) -> str:
    ptr = _pointer_text(decl.pointer_levels)
    return ((ptr + " ") if ptr else "") + decl.name + _arrays_text(decl)


@dataclass
class BuiltFunction:
    parsed: ParsedFunction
    analysis: FunctionAnalysis
    callback_source: str
    wrapper_source: str
    struct_source: str
    prototype_source: str
    metadata_source: str


class _FunctionEmitter:
    """把单个 async 函数按模板 V2.2 生成 callback + wrapper + header 片段。"""

    def __init__(
        self,
        parsed: ParsedFunction,
        analysis: FunctionAnalysis,
        *,
        source: str,
        enable_line: bool,
        source_basename: str,
        legacy_param_names: bool,
        comments: Sequence[Token] = (),
    ):
        self.parsed = parsed
        self.fp = parsed.parser
        self.header = parsed.header
        self.analysis = analysis
        self.plan = analysis.plan
        self.source = source
        self.enable_line = enable_line
        self.source_basename = source_basename

        self.name = self.header.name
        self.priv = "_ctxgen_priv"
        self.co = "co" if legacy_param_names else "_ctxgen_co"
        self.father = "father" if legacy_param_names else "_ctxgen_father"
        self.label_prefix = f"_ctxgen_label_{self.name}_"
        self.end_label = f"_ctxgen_end_{self.name}"
        self.static_prefix = "static " if self.header.storage == "static" else ""
        self.resolve_map = self.fp.resolve_map
        self.body_lines: List[str] = []
        self.priv_used = False
        body_lo = self.header.lbrace.end
        body_hi = self.header.rbrace.start
        self.comments: List[Token] = sorted(
            [c for c in comments if body_lo <= c.start and c.end <= body_hi],
            key=lambda c: c.start,
        )
        self.comment_cursor = 0
        self.rendered_spans: List[Tuple[int, int]] = []
        self.clean_scopes: List[CleanScopeInfo] = list(self.plan.clean_scopes)
        # 函数是否参与取消状态机：至少一个 has_suspend scope。非 cancellable 函数的
        # callback 完全不引用 ctx_clean_num（无 clean 头部、结尾仅注释、早退不写冗余状态）。
        self.cancellable = any(s.has_suspend for s in self.clean_scopes)
        self.scope_by_id: Dict[int, CleanScopeInfo] = {
            s.id: s for s in self.clean_scopes
        }
        self.scope_nodes: Dict[int, ScopeCleanStmt] = {}
        self._collect_scope_nodes(self.parsed.body)
        self.clean_stack: List[CleanScopeInfo] = []
        self.ctrl_stack: List[dict] = []
        self.ctrl_ids: Dict[int, int] = {}
        self.break_needed: Set[int] = set()
        self.continue_needed: Set[int] = set()
        self.suppress_comments = False
        self.suppress_line = False
        self.inline_source = self._make_inline_source()

    def _collect_scope_nodes(self, stmt: object) -> None:
        if isinstance(stmt, ScopeCleanStmt):
            self.scope_nodes[stmt.scope.id] = stmt
            self._collect_scope_nodes(stmt.body)
            self._collect_scope_nodes(stmt.clean_body)
        elif isinstance(stmt, Block):
            for child in stmt.stmts:
                self._collect_scope_nodes(child)
        elif isinstance(stmt, IfStmt):
            self._collect_scope_nodes(stmt.then_stmt)
            if stmt.else_stmt is not None:
                self._collect_scope_nodes(stmt.else_stmt)
        elif isinstance(stmt, (WhileStmt, DoWhileStmt)):
            self._collect_scope_nodes(stmt.body)
        elif isinstance(stmt, ForStmt):
            self._collect_scope_nodes(stmt.body)
        elif isinstance(stmt, SwitchStmt):
            self._collect_scope_nodes(stmt.body)
        elif isinstance(stmt, LabeledStmt):
            self._collect_scope_nodes(stmt.stmt)

    def _make_inline_source(self) -> str:
        """用于内联 clean 副本的源码：抹掉函数体内注释，避免副本重复复制注释。"""

        chars = list(self.source)
        n = len(chars)
        for c in self.comments:
            for k in range(max(0, c.start), min(n, c.end)):
                if chars[k] not in "\r\n":
                    chars[k] = " "
        return "".join(chars)

    # -- 基础渲染 ----------------------------------------------------------
    def _ind(self, level: int) -> str:
        return "    " * level

    def _line_directive(self, line: int) -> str:
        return f'#line {int(line)} "{self.source_basename}"'

    def render(self, toks: Sequence[Token]) -> str:
        if not toks:
            return ""
        src = self.inline_source if self.suppress_comments else self.source
        if len(toks) > 1 and not self.suppress_comments:
            self.rendered_spans.append((toks[0].start, toks[-1].end))
        parts: List[str] = []
        pos = toks[0].start
        for t in toks:
            var = self.resolve_map.get(t.start)
            if var is not None and var.is_frame:
                self.priv_used = True
                parts.append(src[pos:t.start])
                parts.append(f"{self.priv}->{var.name}")
                pos = t.end
        parts.append(src[pos:toks[-1].end])
        return "".join(parts)

    def _emit_raw(self, line: str) -> None:
        self.body_lines.append(line)

    def _emit_comment(self, comment: Token, indent: int) -> None:
        ind = self._ind(indent)
        parts = comment.text.split("\n")
        for idx, part in enumerate(parts):
            if idx == 0:
                self._emit_raw((ind + part) if part else ind.rstrip())
            else:
                # 多行注释：保留原始行内容，避免改写注释文本
                self._emit_raw(part)

    def _flush_comments_before(self, offset: int, indent: int) -> None:
        if self.suppress_comments:
            return
        while self.comment_cursor < len(self.comments):
            c = self.comments[self.comment_cursor]
            if c.start >= offset:
                break
            # 已随表达式源码切片原样输出的注释不再重复输出（如 `a /* c */ + b`）。
            if any(lo < c.start and c.end < hi for lo, hi in self.rendered_spans):
                self.comment_cursor += 1
                continue
            self._emit_comment(c, indent)
            self.comment_cursor += 1

    # -- 用户语句 ----------------------------------------------------------
    def emit_stmt(self, stmt: object, indent: int) -> None:
        ind = self._ind(indent)
        first = _stmt_first_tok(stmt)
        if first is not None and not self.suppress_comments:
            self._flush_comments_before(first.start, indent)
        if isinstance(stmt, Block):
            self._emit_raw(ind + "{")
            for child in stmt.stmts:
                self.emit_stmt(child, indent + 1)
            self._emit_raw(ind + "}")
            return
        if self.enable_line and not self.suppress_line:
            tok = _stmt_first_tok(stmt)
            if tok is not None:
                self._emit_raw(ind + self._line_directive(tok.line))
        if isinstance(stmt, EmptyStmt):
            self._emit_raw(ind + ";")
            return
        if isinstance(stmt, ExprStmt):
            self._emit_raw(ind + self.render(stmt.tokens) + ";")
            return
        if isinstance(stmt, DeclStmt):
            self._emit_decl_stmt(stmt, indent)
            return
        if isinstance(stmt, (AwaitStmt, YieldStmt)):
            self._emit_suspend(None, stmt, indent)
            return
        if isinstance(stmt, AssignAwaitStmt):
            self._emit_suspend(stmt, stmt, indent)
            return
        if isinstance(stmt, DeclAwaitStmt):
            self._emit_suspend(stmt, stmt, indent)
            return
        if isinstance(stmt, IfStmt):
            self._emit_raw(ind + f"if ({self.render(stmt.cond_tokens)}) {{")
            self._emit_body_contents(stmt.then_stmt, indent + 1)
            if stmt.else_stmt is not None:
                self._emit_raw(ind + "} else {")
                self._emit_body_contents(stmt.else_stmt, indent + 1)
            self._emit_raw(ind + "}")
            return
        if isinstance(stmt, WhileStmt):
            self._push_ctrl(stmt, "loop")
            self._emit_raw(ind + f"while ({self.render(stmt.cond_tokens)}) {{")
            self._emit_body_contents(stmt.body, indent + 1)
            self._emit_continue_label(stmt, indent + 1)
            self._emit_raw(ind + "}")
            self._pop_ctrl()
            self._emit_break_label(stmt, indent)
            return
        if isinstance(stmt, DoWhileStmt):
            self._push_ctrl(stmt, "loop")
            self._emit_raw(ind + "do {")
            self._emit_body_contents(stmt.body, indent + 1)
            self._emit_continue_label(stmt, indent + 1)
            self._emit_raw(ind + f"}} while ({self.render(stmt.cond_tokens)});")
            self._pop_ctrl()
            self._emit_break_label(stmt, indent)
            return
        if isinstance(stmt, ForStmt):
            self._push_ctrl(stmt, "loop")
            init_text = self._render_for_init(stmt.init)
            cond_text = self.render(stmt.cond_tokens) if stmt.cond_tokens else ""
            iter_text = self.render(stmt.iter_tokens) if stmt.iter_tokens else ""
            self._emit_raw(ind + f"for ({init_text}; {cond_text}; {iter_text}) {{")
            self._emit_body_contents(stmt.body, indent + 1)
            self._emit_continue_label(stmt, indent + 1)
            self._emit_raw(ind + "}")
            self._pop_ctrl()
            self._emit_break_label(stmt, indent)
            return
        if isinstance(stmt, SwitchStmt):
            self._push_ctrl(stmt, "switch")
            self._emit_raw(ind + f"switch ({self.render(stmt.expr_tokens)}) {{")
            self._emit_body_contents(stmt.body, indent + 1)
            self._emit_raw(ind + "}")
            self._pop_ctrl()
            self._emit_break_label(stmt, indent)
            return
        if isinstance(stmt, ScopeCleanStmt):
            self._emit_scope_clean(stmt, indent)
            return
        if isinstance(stmt, LabeledStmt):
            self._emit_labeled(stmt, indent)
            return
        if isinstance(stmt, BreakStmt):
            self._emit_break_continue("break", indent)
            return
        if isinstance(stmt, ContinueStmt):
            self._emit_break_continue("continue", indent)
            return
        if isinstance(stmt, GotoStmt):
            name = stmt.label_tok.text
            target_ids = list(self.fp.label_scope_stack.get(name, ()))
            cur_ids = [s.id for s in self.clean_stack]
            if target_ids != cur_ids[:len(target_ids)]:
                raise RuntimeError(
                    f"内部错误：goto {name!r} 的目标 clean 作用域栈不是当前前缀（parser 应已报 E3014）"
                )
            depth = len(target_ids)
            if depth < len(self.clean_stack):
                for scope in reversed(self.clean_stack[depth:]):
                    self._emit_inline_clean(scope, indent)
                if self.cancellable:
                    self._emit_raw(
                        ind + f"{self.co}->{CLEAN_FIELD} = {self._active_clean_id(depth)};"
                    )
            self._emit_raw(ind + f"goto {name};")
            return
        if isinstance(stmt, ReturnStmt):
            if not self.header.is_void_return:
                expr_text = self.render(stmt.expr_tokens) if stmt.expr_tokens else ""
                self.priv_used = True
                self._emit_raw(ind + f"{self.priv}->{CORETVAL_NAME} = {expr_text};")
            if self.clean_stack:
                for scope in reversed(self.clean_stack):
                    self._emit_inline_clean(scope, indent)
                if self.cancellable:
                    self._emit_raw(ind + f"{self.co}->{CLEAN_FIELD} = 0;")
            self._emit_raw(ind + f"goto {self.end_label};")
            return
        raise RuntimeError(f"内部错误：无法生成语句 {type(stmt).__name__}")

    def _emit_body_contents(self, body: object, indent: int) -> None:
        if isinstance(body, Block):
            for child in body.stmts:
                self.emit_stmt(child, indent)
        else:
            self.emit_stmt(body, indent)

    # -- clean scope 控制流辅助（task-16） ----------------------------------
    def _push_ctrl(self, node: object, kind: str) -> dict:
        seq = self.ctrl_ids.get(id(node))
        entry = {
            "node": node,
            "kind": kind,
            "depth": len(self.clean_stack),
            "seq": seq,
            "break_label": f"_ctxgen_break_{self.name}_{seq}" if seq is not None else None,
            "continue_label": (
                f"_ctxgen_continue_{self.name}_{seq}" if seq is not None else None
            ),
        }
        self.ctrl_stack.append(entry)
        return entry

    def _pop_ctrl(self) -> None:
        if self.ctrl_stack:
            self.ctrl_stack.pop()

    def _emit_break_label(self, node: object, indent: int) -> None:
        seq = self.ctrl_ids.get(id(node))
        if seq is not None and id(node) in self.break_needed:
            self._emit_raw(self._ind(indent) + f"_ctxgen_break_{self.name}_{seq}: ;")

    def _emit_continue_label(self, node: object, indent: int) -> None:
        seq = self.ctrl_ids.get(id(node))
        if seq is not None and id(node) in self.continue_needed:
            self._emit_raw(self._ind(indent) + f"_ctxgen_continue_{self.name}_{seq}: ;")

    def _emit_break_continue(self, kind: str, indent: int) -> None:
        target: Optional[dict] = None
        for entry in reversed(self.ctrl_stack):
            if kind == "break" or entry["kind"] == "loop":
                target = entry
                break
        if target is None:
            self._emit_raw(self._ind(indent) + kind + ";")
            return
        depth = target["depth"]
        exited = len(self.clean_stack) - depth
        if exited <= 0:
            # 目标循环/switch 位于当前最内层 scope 内（比 _scope 的 do-while 更近），
            # 或当前不在 scope 内：字面 break/continue 绑定正确。
            self._emit_raw(self._ind(indent) + kind + ";")
            return
        for scope in reversed(self.clean_stack[depth:]):
            self._emit_inline_clean(scope, indent)
        if self.cancellable:
            self._emit_raw(
                self._ind(indent) + f"{self.co}->{CLEAN_FIELD} = {self._active_clean_id(depth)};"
            )
        label = target["break_label"] if kind == "break" else target["continue_label"]
        if label is None:
            raise RuntimeError("内部错误：跨 scope 的 break/continue 缺少生成目标标签")
        self._emit_raw(self._ind(indent) + f"goto {label};")

    def _emit_clean_body(self, scope: CleanScopeInfo, indent: int) -> None:
        saved_ctrl = self.ctrl_stack
        self.ctrl_stack = []
        try:
            self._emit_clean_stmts(scope, indent)
        finally:
            self.ctrl_stack = saved_ctrl

    def _emit_clean_stmts(self, scope: CleanScopeInfo, indent: int) -> None:
        node = self.scope_nodes.get(scope.id)
        if node is None:
            raise RuntimeError(f"内部错误：找不到 clean scope id={scope.id} 的 AST")
        for child in node.clean_body.stmts:
            self.emit_stmt(child, indent)

    def _active_clean_id(self, depth: int) -> int:
        """目标层级仍活动、且参与取消状态机的最近 has_suspend scope id（无则 0）。"""

        for scope in reversed(self.clean_stack[:depth]):
            if scope.has_suspend:
                return scope.id
        return 0

    def _emit_inline_clean(self, scope: CleanScopeInfo, indent: int) -> None:
        """内联清理副本：独立块、仅 clean 体语句、抑制注释/flush/#line。"""

        ind = self._ind(indent)
        self._emit_raw(ind + "{")
        saved_comments = self.suppress_comments
        saved_line = self.suppress_line
        self.suppress_comments = True
        self.suppress_line = True
        try:
            self._emit_clean_stmts(scope, indent + 1)
        finally:
            self.suppress_comments = saved_comments
            self.suppress_line = saved_line
        self._emit_raw(ind + "}")

    def _precompute_control_labels(self) -> None:
        """预扫描 AST：为循环/switch 分配稳定序号，确定哪些 break/continue 生成目标标签。

        只有跨出至少一层 `_scope` 的 break/continue 才需要 goto 目标标签（字面 break/
        continue 会被 `_scope` 展开的 do-while 捕获）。标签按目标 loop/switch 共用；
        不在任何跨层跳转中使用的标签不输出（避免 -Wunused-label）。
        """

        self.ctrl_ids = {}
        self.break_needed = set()
        self.continue_needed = set()
        counter = [0]

        def new_ctrl(node: object, kind: str, depth: int) -> dict:
            counter[0] += 1
            seq = counter[0]
            self.ctrl_ids[id(node)] = seq
            return {"node": node, "kind": kind, "depth": depth, "seq": seq}

        def visit(stmt: object, depth: int, ctrl: List[dict]) -> None:
            if isinstance(stmt, Block):
                for child in stmt.stmts:
                    visit(child, depth, ctrl)
            elif isinstance(stmt, ScopeCleanStmt):
                visit(stmt.body, depth + 1, ctrl)
                # clean 内 break/continue 只能指向 clean 自己的 loop/switch；用独立控制栈
                visit(stmt.clean_body, depth + 1, [])
            elif isinstance(stmt, IfStmt):
                visit(stmt.then_stmt, depth, ctrl)
                if stmt.else_stmt is not None:
                    visit(stmt.else_stmt, depth, ctrl)
            elif isinstance(stmt, (WhileStmt, DoWhileStmt, ForStmt)):
                entry = new_ctrl(stmt, "loop", depth)
                visit(stmt.body, depth, ctrl + [entry])
            elif isinstance(stmt, SwitchStmt):
                entry = new_ctrl(stmt, "switch", depth)
                visit(stmt.body, depth, ctrl + [entry])
            elif isinstance(stmt, LabeledStmt):
                visit(stmt.stmt, depth, ctrl)
            elif isinstance(stmt, BreakStmt):
                target = None
                for entry in reversed(ctrl):
                    target = entry
                    break
                if target is not None and depth > target["depth"]:
                    self.break_needed.add(id(target["node"]))
            elif isinstance(stmt, ContinueStmt):
                target = None
                for entry in reversed(ctrl):
                    if entry["kind"] == "loop":
                        target = entry
                        break
                if target is not None and depth > target["depth"]:
                    self.continue_needed.add(id(target["node"]))

        visit(self.parsed.body, 0, [])

    def _emit_scope_clean(self, stmt: ScopeCleanStmt, indent: int) -> None:
        ind = self._ind(indent)
        scope = stmt.scope
        self.clean_stack.append(scope)
        try:
            self._emit_raw(ind + "_scope {")
            if scope.has_suspend:
                self._emit_raw(ind + f"    {self.co}->{CLEAN_FIELD} = {scope.id};")
            for child in stmt.body.stmts:
                self.emit_stmt(child, indent + 1)
            if not self.suppress_comments:
                self._flush_comments_before(stmt.clean_body.lbrace.start, indent)
            self._emit_raw(ind + "} _clean {")
            if scope.has_suspend:
                self._emit_raw(ind + f"    {scope.label}: ;")
            self._emit_clean_body(scope, indent + 1)
            if not self.suppress_comments:
                self._flush_comments_before(stmt.clean_body.rbrace.start + 1, indent + 1)
            if scope.has_suspend:
                if scope.parent_id:
                    parent = self.scope_by_id[scope.parent_id]
                    self._emit_raw(
                        ind
                        + f"    if({self.co}->{CLEAN_FIELD} & 0x8000) goto {parent.label}; "
                        + f"else {self.co}->{CLEAN_FIELD} = {parent.id};"
                    )
                else:
                    self._emit_raw(ind + f"    if({self.co}->{CLEAN_FIELD} & 0x8000){{")
                    self._emit_raw(ind + f"        {self.co}->{CLEAN_FIELD} = 0x8000;")
                    self._emit_raw(ind + "        return 0;")
                    self._emit_raw(ind + f"    }}else {self.co}->{CLEAN_FIELD} = 0;")
            else:
                # 无挂起 scope 不参与取消状态机：不写 ctx_clean_num、不生成 label/cancel 分支；
                # 正常 fallthrough 后保持当前（外层最近 has_suspend scope 的）状态不变。
                pass
            self._emit_raw(ind + "}")
        finally:
            self.clean_stack.pop()

    def _emit_labeled(self, stmt: LabeledStmt, indent: int) -> None:
        ind = self._ind(indent)
        labels: List[Label] = []
        inner: object = stmt
        while isinstance(inner, LabeledStmt):
            labels.extend(inner.labels)
            inner = inner.stmt
        for label in labels:
            if isinstance(label, CaseLabel):
                # GCC -Wextra 会开启 -Wimplicit-fallthrough；统一补标准注释，
                # 避免翻译后语句紧邻下一个 case 标签时引入 -Werror 告警。
                self._emit_raw(ind + "/* fall through */")
                if label.is_default:
                    self._emit_raw(ind + "default:")
                else:
                    self._emit_raw(ind + f"case {self.render(label.value_tokens)}:")
            elif isinstance(label, UserLabel):
                self._emit_raw(ind + f"{label.name}:")
        if isinstance(inner, DeclStmt):
            # C99：标签后不能直接跟声明；插入空语句。
            self._emit_raw(ind + ";")
            self.emit_stmt(inner, indent)
        elif isinstance(inner, EmptyStmt):
            self._emit_raw(ind + ";")
        else:
            self.emit_stmt(inner, indent)

    # -- 声明 --------------------------------------------------------------
    def _emit_decl_stmt(self, stmt: DeclStmt, indent: int) -> None:
        ind = self._ind(indent)
        for decl, var in zip(stmt.declarators, stmt.vars):
            init = decl.initializer
            if var.promoted:
                if init is None:
                    continue
                self.priv_used = True
                target = f"{self.priv}->{var.name}"
                if init.kind == "brace":
                    typ = _field_type_text(stmt.specs, decl)
                    self._emit_raw(ind + f"{target} = ({typ}){self.render(init.tokens)};")
                elif init.kind == "expr":
                    self._emit_raw(ind + f"{target} = {self.render(init.tokens)};")
                elif init.kind == "await":
                    # 不应出现：声明挂起由 DeclAwaitStmt 处理
                    raise RuntimeError("内部错误：DeclStmt 含 await 初始化器")
                continue
            decl_text = _local_decl_text(stmt.specs, decl)
            if init is None:
                self._emit_raw(ind + decl_text + ";")
            elif init.kind in ("expr", "brace"):
                self._emit_raw(ind + f"{decl_text} = {self.render(init.tokens)};")
            else:
                raise RuntimeError("内部错误：未提升变量含 await 初始化器")

    def _render_for_init(self, init: Optional[object]) -> str:
        if init is None:
            return ""
        if isinstance(init, ExprStmt):
            return self.render(init.tokens)
        if isinstance(init, DeclStmt):
            promoted_flags = [v.promoted for v in init.vars]
            if any(promoted_flags) and not all(promoted_flags):
                raise RuntimeError(
                    "内部错误：for 初始化变量提升状态不一致（分析阶段应整组提升）"
                )
            if all(promoted_flags):
                parts: List[str] = []
                for decl, var in zip(init.declarators, init.vars):
                    if decl.initializer is None:
                        continue
                    self.priv_used = True
                    target = f"{self.priv}->{var.name}"
                    if decl.initializer.kind == "brace":
                        typ = _field_type_text(init.specs, decl)
                        parts.append(f"{target} = ({typ}){self.render(decl.initializer.tokens)}")
                    elif decl.initializer.kind == "expr":
                        parts.append(f"{target} = {self.render(decl.initializer.tokens)}")
                    else:
                        raise RuntimeError("内部错误：for 初始化中含挂起初始化器")
                return ", ".join(parts)
            base = _local_type_text(init.specs)
            decl_parts: List[str] = []
            for decl in init.declarators:
                dtxt = _declarator_text_original(decl)
                if decl.initializer is not None:
                    if decl.initializer.kind not in ("expr", "brace"):
                        raise RuntimeError("内部错误：for 初始化中含 await 初始化器")
                    dtxt += " = " + self.render(decl.initializer.tokens)
                decl_parts.append(dtxt)
            return base + " " + ", ".join(decl_parts)
        raise RuntimeError(f"内部错误：未知 for 初始化节点 {type(init).__name__}")

    # -- 挂起生成 ----------------------------------------------------------
    def _emit_suspend(self, receiver: Optional[object], stmt: object, indent: int) -> None:
        ind = self._ind(indent)
        call: AwaitCall = stmt.call  # type: ignore[attr-defined]
        step: int = stmt.step       # type: ignore[attr-defined]
        kind = call.kind
        label = f"{self.label_prefix}{step}"
        if kind == "yield":
            self._emit_raw(ind + "/* BEGIN: 检测到 _yield 关键字，替换 */")
            self._emit_raw(ind + f"{self.co}->step = {step};")
            self._emit_raw(ind + f"ctx_coro_wake({self.co}, 0); // 0 代表 0 tick 后唤醒")
            self._emit_raw(ind + "return 0; // 出让")
            self._emit_raw(f"{label}: ;")
            self._emit_raw(ind + "/* END: 检测到 _yield 关键字，替换 */")
            return

        callee = call.callee or ""
        args_text = self.render(call.args_tokens) if call.args_tokens else ""
        if kind == "await_static":
            obj_text = self.render(call.obj_tokens)
            second = obj_text + (", " + args_text if args_text else "")
            begin = "/* BEGIN: 检测到 _await_static 关键字，替换 */"
            end = "/* END: 检测到 _await_static 关键字，替换 */"
        else:
            second = "NULL" + (", " + args_text if args_text else "")
            begin = "/* BEGIN: 检测到 _await 关键字，替换 */"
            end = "/* END: 检测到 _await 关键字，替换 */"

        self._emit_raw(ind + begin)
        self._emit_raw(ind + f"{self.co}->step = {step};")
        self._emit_raw(ind + f"_co_{callee}({self.co}, {second});")
        self._emit_raw(ind + "return 0; // 出让")
        self._emit_raw(f"{label}: ;")

        receiver_kind: Optional[str] = None
        receiver_var: Optional[VarInfo] = None
        if isinstance(stmt, DeclAwaitStmt):
            receiver_kind = "decl"
            receiver_var = stmt.var
        elif isinstance(stmt, AssignAwaitStmt):
            receiver_kind = stmt.receiver_kind
            receiver_var = stmt.receiver_var

        if receiver_kind is None:
            # 无接收者：若有自定义 retval 宏，按其约定以表达式语句调用一次以消费状态。
            self._emit_raw(ind + f"#ifdef __ctx_customize_retval_{callee}")
            self._emit_raw(ind + f"(void)__ctx_customize_retval_{callee}({self.co});")
            self._emit_raw(ind + "#endif")
        else:
            if isinstance(stmt, DeclAwaitStmt):
                var = stmt.var
                if var.promoted:
                    self.priv_used = True
                    target = f"{self.priv}->{var.name}"
                    target_is_decl = False
                else:
                    target = _local_decl_text(stmt.specs, stmt.declarator)
                    target_is_decl = True
            else:
                assert isinstance(stmt, AssignAwaitStmt)
                target = self.render(stmt.lhs_tokens)
                target_is_decl = False
            default_rhs = (
                f"((struct _coval_{callee} *)({self.co}->son->prv_data))->{CORETVAL_NAME}"
            )
            custom_rhs = f"__ctx_customize_retval_{callee}({self.co})"
            if target_is_decl:
                default_line = f"{target} = {default_rhs};"
                custom_line = f"{target} = {custom_rhs};"
            else:
                default_line = f"{target} = {default_rhs};"
                custom_line = f"{target} = {custom_rhs};"
            self._emit_raw(ind + f"#ifndef __ctx_customize_retval_{callee}")
            self._emit_raw(ind + default_line)
            self._emit_raw(ind + "#else")
            self._emit_raw(ind + custom_line)
            self._emit_raw(ind + "#endif")

        # 先清除子协程 stale father 链（静态对象/no-free 场景必须在释放后仍安全；动态对象
        # 在 free 之前清，避免写已释放内存），之后才 free 并清 co->son。
        self._emit_raw(ind + f"if({self.co}->son != NULL) {self.co}->son->father = NULL;")
        if kind == "await":
            self._emit_raw(ind + f"#ifndef __ctx_customize_no_free_{callee}")
            self._emit_raw(ind + "// free 子协程对象")
            self._emit_raw(ind + f"ctx_mem_data_free({self.co}->son->prv_data);")
            self._emit_raw(ind + f"ctx_mem_free({self.co}->son);")
            self._emit_raw(ind + "#endif")
        self._emit_raw(ind + f"{self.co}->son = NULL;")
        self._emit_raw(ind + end)

    # -- callback / wrapper / header 片段 ----------------------------------
    def build_callback(self) -> str:
        self.body_lines = []
        self.comment_cursor = 0
        self.priv_used = False
        self.clean_stack = []
        self.ctrl_stack = []
        self._precompute_control_labels()
        if self.enable_line:
            self._emit_raw(self._line_directive(self.header.lbrace.line))
        for stmt in self.parsed.body.stmts:
            self.emit_stmt(stmt, 1)
        self._flush_comments_before(self.header.rbrace.start + 1, 1)

        lines: List[str] = []
        lines.append(
            f"{self.static_prefix}uint8_t _cocb_{self.name}(struct coro_stu *{self.co}) {{"
        )
        lines.append(
            f"    struct _coval_{self.name} *{self.priv} = "
            f"(struct _coval_{self.name} *){self.co}->prv_data;"
        )
        if self.header.storage == "static":
            # 源文件里的原始 static async 函数体仍会被编译；仅由生成 wrapper/回调调用时
            # GCC 可能报 -Wunused-function。此引用放在 callback 顶部（用户局部声明之前，
            # 且 callback 没有用户形参，只有生成形参 co/_ctxgen_co），避免像 wrapper 那样
            # 被与函数同名的用户参数遮蔽；函数名为 co/father 时回退形参规则保证不遮蔽。
            lines.append(
                f"    (void){self.name}; // 原始 static async 函数已使用（避免 -Wunused-function）"
            )
        # 只有真正生成了帧字段/返回值访问才算使用；用户注释/字符串中的
        # `_ctxgen_priv` 文本不能充当使用（否则自检会报缺少 (void)）。
        if not self.priv_used:
            lines.append(f"    (void){self.priv};")
        # clean 取消检查前缀：仅当函数至少含一个 has_suspend scope 时生成，且必须在
        # 任何用户代码与 step switch 之前。无 has_suspend scope 的函数（无 scope 或仅
        # 无挂起 scope）完全不生成 clean 头部，生成器也不在 callback 中经 co 访问
        # ctx_clean_num（用户代码读取公开字段不受影响）。
        cancellable_scopes = [s for s in self.clean_scopes if s.has_suspend]
        if cancellable_scopes:
            lines.append("")
            lines.append(f"    if({self.co}->{CLEAN_FIELD} & 0x8000){{")
            lines.append(f"        switch({self.co}->{CLEAN_FIELD} & 0x7FFF){{")
            for scope in cancellable_scopes:
                lines.append(f"            case {scope.id}: goto {scope.label};")
            lines.append("            default: return 0;")
            lines.append("        }")
            lines.append("    }")
        if self.plan.suspension_count > 0:
            lines.append("")
            lines.append(f"    switch({self.co}->step){{")
            for step in range(1, self.plan.suspension_count + 1):
                lines.append(
                    f"        case {step}: goto {self.label_prefix}{step};"
                )
            lines.append("    }")
        lines.append("")
        lines.extend(self.body_lines)
        if self.fp.has_user_return:
            lines.append(f"{self.end_label}: ;")
        # callback 正常结束不再生成有效 clean 状态写回（与 step 复位一样仅保留注释）：
        # 清理状态由各 scope 正常出口与早退内联清理恢复；wrapper 仍初始化
        # ctx_clean_num = 0。注释行不是有效代码（词法器跳过注释，自检不视为引用）。
        lines.append(f"    // {self.co}->{CLEAN_FIELD} = 0; // 复位清理状态")
        lines.append("    // co->step = 0; // 复位状态机")
        lines.append(f"    if({self.co}->father == NULL){{ // 没有父协程则自己 free 自己")
        lines.append(f"        ctx_mem_data_free({self.co}->prv_data);")
        lines.append(f"        ctx_mem_free({self.co});")
        lines.append("        return 1;")
        lines.append("    }else {")
        lines.append("        // 唤醒父协程")
        lines.append(f"        ctx_coro_wake({self.co}->father, 0); // 0 代表 0 tick 后唤醒")
        lines.append("        return 0;")
        lines.append("    }")
        lines.append("}")
        return "\n".join(lines) + "\n"

    def _param_list(self) -> str:
        parts = [
            f"struct coro_stu *{self.father}",
            f"struct coro_stu *{self.co}",
        ]
        for p in self.header.params:
            parts.append(_param_decl_text(p.specs, p.declarator))
        return ", ".join(parts)

    def build_wrapper(self) -> str:
        params = self._param_list()
        lines: List[str] = []
        lines.append(f"{self.static_prefix}struct coro_stu* _co_{self.name}({params}) {{")
        lines.append(f"    struct _coval_{self.name} *{self.priv};")
        lines.append("")
        lines.append("    // 如果传进来的对象是空，那么代表外界期望动态创建这个协程的对象")
        lines.append(f"    if({self.co} == NULL){{")
        lines.append("        // 动态分配")
        lines.append(
            f"        {self.co} = (struct coro_stu *)ctx_mem_alloc(sizeof(struct coro_stu));"
        )
        lines.append(f"        if({self.co} == NULL){{")
        lines.append("            // ctx_mem_alloc 函数内部会发布错误事件，不在这里重复处理")
        lines.append("            return NULL;")
        lines.append("        }")
        lines.append(
            f"        {self.co}->prv_data = (struct _coval_{self.name} *)"
            f"ctx_mem_data_alloc(sizeof(struct _coval_{self.name}));"
        )
        lines.append(f"        if({self.co}->prv_data == NULL){{")
        lines.append("            // free 对象")
        lines.append(f"            ctx_mem_free({self.co});")
        lines.append("            // ctx_mem_data_alloc 函数内部会发布错误事件，不在这里重复处理")
        lines.append("            return NULL;")
        lines.append("        }")
        lines.append("    }")
        lines.append(
            f"    {self.priv} = (struct _coval_{self.name} *){self.co}->prv_data;"
        )
        if not self.header.params:
            lines.append(f"    (void){self.priv};")
        lines.append("")
        lines.append("    // 初始化协程对象")
        lines.append(f"    {self.co}->father = {self.father};")
        lines.append("    // 配置状态机回调")
        lines.append(f"    ctx_coro_init({self.co}, _cocb_{self.name});")
        lines.append("")
        lines.append("    /* BEGIN: 根据实际情况生成不同的初始化参数变量内容 */")
        if self.header.params:
            for p in self.header.params:
                pname = p.declarator.name
                lines.append(f"    {self.priv}->{pname} = {pname};")
        else:
            lines.append("    /* 无参数需要初始化 */")
        lines.append("    /* END: 根据实际情况生成不同的初始化参数和局部变量内容 */")
        lines.append("")
        lines.append("    // 运行/启动该任务")
        lines.append(f"    {self.co}->step = 0;")
        lines.append(f"    {self.co}->{CLEAN_FIELD} = 0;")
        lines.append(f"    {self.co}->something = 0;")
        lines.append("    #if (ltx_cfg_CORE_NUM > 1)")
        lines.append(f"    {self.co}->flag_is_paused = 0;")
        lines.append("    #endif")
        lines.append(f"    if({self.father} != NULL){{")
        lines.append("        #if (ltx_cfg_CORE_NUM == 1)")
        lines.append(f"        {self.father}->son = {self.co};")
        lines.append(
            "        // 如果是 _async 函数使用 _await/_await_static 调用，那么就地运行到出让点，"
            "不必等调度器调度，减少调度切换次数"
        )
        lines.append(f"        _cocb_{self.name}({self.co});")
        lines.append("        #else")
        lines.append("        _LTX_CRITICAL_INTO();")
        lines.append(f"        {self.father}->son = {self.co};")
        lines.append("        // 如果是被另一颗核心暂停，那么不启动子协程。")
        lines.append(f"        if({self.father}->flag_is_paused){{")
        lines.append(f"            {self.father}->flag_is_paused = 0;")
        lines.append("            _LTX_CRITICAL_OUTO();")
        lines.append(f"            return {self.co};")
        lines.append("        }")
        lines.append("        _LTX_CRITICAL_OUTO();")
        lines.append("")
        lines.append(f"        _cocb_{self.name}({self.co});")
        lines.append("        #endif")
        lines.append("    }else {")
        lines.append(
            "        // 如果是非 _async 函数调用 _start_async 创建异步任务，那么不立即执行内容，"
            "而是等调度器调度，利于业务启停控制"
        )
        lines.append(
            f"        ctx_coro_wake({self.co}, 0); // 0 代表 0 tick 后唤醒，也就是告诉调度器尽快唤醒"
        )
        lines.append("    }")
        lines.append("")
        lines.append(f"    return {self.co};")
        lines.append("}")
        return "\n".join(lines) + "\n"

    def build_struct(self) -> str:
        n_params = len(self.header.params)
        fields = self.plan.frame_fields
        param_fields = fields[:n_params]
        local_fields = fields[n_params:]
        retval_field = f"{self.header.retval_type_text} {CORETVAL_NAME};"
        lines: List[str] = []
        lines.append(f"struct _coval_{self.name} {{")
        lines.append("    // 参数")
        lines.extend("    " + f for f in param_fields) if param_fields else lines.append("    // (无)")
        lines.append("")
        lines.append("    // 需要持久化的局部变量")
        lines.extend("    " + f for f in local_fields) if local_fields else lines.append("    // (无)")
        lines.append("")
        lines.append("    // 返回值")
        lines.append(f"    {retval_field}")
        lines.append("};")
        return "\n".join(lines) + "\n"

    def build_prototype(self) -> str:
        return f"{self.static_prefix}struct coro_stu* _co_{self.name}({self._param_list()});\n"

    def build_metadata(self) -> str:
        h = self.header
        plan = self.plan
        lines = ["/**"]
        lines.append(" * 识别到 _async 关键字")
        lines.append(f" * 函数名称: {plan.name}")
        lines.append(f" * 返回类型: {plan.return_type}")
        lines.append(f" * 起始行号: {h.async_tok.line}")
        lines.append(f" * 终止行号: {h.end_line}")
        if h.storage == "static":
            lines.append(" * 链接属性: static（传播到 _cocb_/_co_ 定义与原型）")
        lines.append(" * ")
        lines.append(" * 参数: ")
        if h.params:
            for p in h.params:
                lines.append(f" *       {_param_decl_text(p.specs, p.declarator)}")
        else:
            lines.append(" *       (无)")
        lines.append(" * ")
        lines.append(" * 需要提升的局部变量: ")
        if self.analysis.promoted_vars:
            for var in self.analysis.promoted_vars:
                assert var.specs is not None and var.declarator is not None
                lines.append(f" *       {_field_decl_text(var.specs, var.declarator)}")
        else:
            lines.append(" *       (无)")
        lines.append(" * ")
        lines.append(" * 挂起点: ")
        if plan.steps:
            for st in plan.steps:
                if st.kind == "yield":
                    lines.append(f" *       step {st.step}: _yield() @ line {st.line}")
                else:
                    recv = st.receiver_name if st.receiver_name is not None else "(无接收者)"
                    lines.append(
                        f" *       step {st.step}: {st.kind} {st.callee} @ line {st.line} "
                        f"receiver={recv}"
                    )
        else:
            lines.append(" *       (无)")
        if self.analysis.safe_locals:
            lines.append(" * ")
            lines.append(" * _var_local 安全留栈: " + ", ".join(self.analysis.safe_locals))
        lines.append(" * ")
        lines.append(" * 清理点: ")
        if plan.clean_scopes:
            for sc in plan.clean_scopes:
                forced = ",".join(sc.forced_promoted) if sc.forced_promoted else "(none)"
                lines.append(
                    f" *       id={sc.id} path={sc.path} label={sc.label} "
                    f"parent={sc.parent_id} line={sc.line} column={sc.column} "
                    f"has_suspend={'true' if sc.has_suspend else 'false'} "
                    f"forced_promoted={forced}"
                )
        else:
            lines.append(" *       (无)")
        lines.append(" */")
        return "\n".join(lines) + "\n"

    def build(self) -> BuiltFunction:
        callback = self.build_callback()
        wrapper = self.build_wrapper()
        return BuiltFunction(
            parsed=self.parsed,
            analysis=self.analysis,
            callback_source=callback,
            wrapper_source=wrapper,
            struct_source=self.build_struct(),
            prototype_source=self.build_prototype(),
            metadata_source=self.build_metadata(),
        )


# ============================================================================
# 10. 生成后自检（失败一律 E4001，绝不写文件）
# ============================================================================

_LINE_DIRECTIVE_RE = re.compile(r'^[ \t]*#line[ \t]+(\d+)[ \t]+"([^"]*)"[ \t]*$')
_HEADER_GUARD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _make_header_guard(header_basename: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", header_basename.upper())
    guard = "CTX_CO_" + sanitized
    # 非 ASCII 等无法 1:1 映射的 basename 可能被清洗成同一串；追加内容哈希保证唯一。
    if any(
        ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_."
        for ch in header_basename
    ):
        digest = hashlib.sha256(header_basename.encode("utf-8")).hexdigest()[:8].upper()
        if not guard.endswith("_"):
            guard += "_"
        guard += digest
    if not guard.endswith("_"):
        guard += "_"
    if not _HEADER_GUARD_RE.match(guard) or not guard.startswith("CTX_CO_"):
        guard = "CTX_CO_GENERATED_H_"
    return guard


def _header_basename_for(source_filename: str) -> str:
    base = os.path.splitext(source_filename)[0]
    return os.path.basename(base + ".c.coro.h")


def _coro_basename_for(source_filename: str) -> str:
    base = os.path.splitext(source_filename)[0]
    return os.path.basename(base + ".c.coro")


@dataclass(frozen=True)
class _MTok:
    """宏替换体/参数扫描用的最小 token（kind 与 Token 对齐：IDENT/PUNCT/...）。"""

    kind: str
    text: str


@dataclass
class MacroDef:
    name: str
    token: Token
    offset: int
    is_function_like: bool
    params: List[str]              # 固定形参名（不含 variadic 的 __VA_ARGS__）
    variadic: bool
    body_tokens: List[_MTok]
    free_idents: Set[str]          # 去除形参/成员名/tag 名后的自由标识符
    body_idents: Set[str]          # 替换体中所有标识符（含形参）
    direct_dangerous: Set[str]     # 被 # / ## 直接使用的形参名

    def params_all(self) -> List[str]:
        return self.params + (["__VA_ARGS__"] if self.variadic else [])

    def param_for_arg(self, j: int) -> Optional[str]:
        if j < len(self.params):
            return self.params[j]
        if self.variadic:
            return "__VA_ARGS__"
        return None


def _normalize_macro_text(text: str) -> str:
    # C 翻译阶段 2：反斜杠-换行被删除（token 拼接）。
    return text.replace("\\\n", "")


def _skip_macro_ws_comments(text: str, pos: int) -> int:
    n = len(text)
    while pos < n:
        c = text[pos]
        if c in " \t\r\n\f\v":
            pos += 1
            continue
        if c == "/" and pos + 1 < n and text[pos + 1] == "*":
            j = text.find("*/", pos + 2)
            pos = n if j < 0 else j + 2
            continue
        if c == "/" and pos + 1 < n and text[pos + 1] == "/":
            return n
        break
    return pos


def _scan_macro_tokens(text: str) -> List[_MTok]:
    """扫描宏替换体（已去续行）：提取标识符/数字/标点/字面量占位，跳过注释/字符串内容。"""

    toks: List[_MTok] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n\f\v":
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == '"' or c == "'":
            q = c
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == q:
                    i += 1
                    break
                i += 1
            toks.append(_MTok("LITERAL", q))
            continue
        if _is_ident_start(c):
            j = i + 1
            while j < n and _is_ident_char(text[j]):
                j += 1
            toks.append(_MTok("IDENT", text[i:j]))
            i = j
            continue
        if "0" <= c <= "9":
            j = i + 1
            while j < n and (_is_ident_char(text[j]) or text[j] == "."):
                j += 1
            toks.append(_MTok("NUMBER", text[i:j]))
            i = j
            continue
        if text.startswith("##", i):
            toks.append(_MTok("PUNCT", "##"))
            i += 2
            continue
        if text.startswith("...", i):
            toks.append(_MTok("PUNCT", "..."))
            i += 3
            continue
        toks.append(_MTok("PUNCT", c))
        i += 1
    return toks


def _parse_macro_define(tok: Token) -> Optional[MacroDef]:
    text = _normalize_macro_text(tok.text)
    n = len(text)
    i = 0
    while i < n and text[i] in " \t\f\v\r\n":
        i += 1
    if i >= n or text[i] != "#":
        return None
    i = _skip_macro_ws_comments(text, i + 1)
    if not text.startswith("define", i) or (i + 6 < n and _is_ident_char(text[i + 6])):
        return None
    i = _skip_macro_ws_comments(text, i + 6)
    if i >= n or not _is_ident_start(text[i]):
        return None
    j = i + 1
    while j < n and _is_ident_char(text[j]):
        j += 1
    name = text[i:j]
    is_function_like = False
    params: List[str] = []
    variadic = False
    body_start = j
    if j < n and text[j] == "(":
        is_function_like = True
        k = j + 1
        buf: List[str] = []
        while k < n and text[k] != ")":
            c = text[k]
            if c == ",":
                p = "".join(buf).strip()
                if p:
                    params.append(p)
                buf = []
                k += 1
                continue
            if text.startswith("...", k):
                variadic = True
                k += 3
                continue
            buf.append(c)
            k += 1
        if k >= n:
            return None
        last = "".join(buf).strip()
        if last:
            params.append(last)
        params = [
            p for p in params
            if p and _is_ident_start(p[0]) and all(_is_ident_char(ch) for ch in p)
        ]
        body_start = k + 1
    body_tokens = _scan_macro_tokens(text[body_start:])
    params_all = params + (["__VA_ARGS__"] if variadic else [])
    params_set = set(params_all)
    free: Set[str] = set()
    body_idents: Set[str] = set()
    for idx, t in enumerate(body_tokens):
        if t.kind != "IDENT":
            continue
        body_idents.add(t.text)
        if t.text in params_set:
            continue
        prev = body_tokens[idx - 1] if idx > 0 else None
        if prev is not None and prev.text in (".", "->"):
            continue  # 成员名
        if prev is not None and prev.text in ("struct", "union", "enum"):
            continue  # tag 名
        free.add(t.text)
    dangerous: Set[str] = set()
    if is_function_like:
        for idx, t in enumerate(body_tokens):
            if t.kind != "IDENT" or t.text not in params_set:
                continue
            prev = body_tokens[idx - 1] if idx > 0 else None
            nxt = body_tokens[idx + 1] if idx + 1 < len(body_tokens) else None
            if prev is not None and prev.text == "#":
                dangerous.add(t.text)
            if prev is not None and prev.text == "##":
                # GNU 扩展 `, ##__VA_ARGS__` 是逗号消去惯用法，不是把实参文本粘贴进
                # 记号；不要因此误伤常见日志宏（其他 ## 用法仍按粘贴处理）。
                comma_elision = (
                    t.text == "__VA_ARGS__"
                    and idx >= 2
                    and body_tokens[idx - 2].text == ","
                )
                if not comma_elision:
                    dangerous.add(t.text)
            if nxt is not None and nxt.text == "##":
                dangerous.add(t.text)
    return MacroDef(
        name=name,
        token=tok,
        offset=tok.start,
        is_function_like=is_function_like,
        params=params,
        variadic=variadic,
        body_tokens=body_tokens,
        free_idents=free,
        body_idents=body_idents,
        direct_dangerous=dangerous,
    )


def _parse_macro_undef(tok: Token) -> Optional[str]:
    text = _normalize_macro_text(tok.text)
    n = len(text)
    i = 0
    while i < n and text[i] in " \t\f\v\r\n":
        i += 1
    if i >= n or text[i] != "#":
        return None
    i = _skip_macro_ws_comments(text, i + 1)
    if not text.startswith("undef", i) or (i + 5 < n and _is_ident_char(text[i + 5])):
        return None
    i = _skip_macro_ws_comments(text, i + 5)
    if i >= n or not _is_ident_start(text[i]):
        return None
    j = i + 1
    while j < n and _is_ident_char(text[j]):
        j += 1
    return text[i:j]


def _pp_include_path(tok_text: str) -> Optional[str]:
    """若 PP token 是 `#include "path"` / `#include <path>`，返回路径文本；否则 None。"""

    text = _normalize_macro_text(tok_text)
    n = len(text)
    i = 0
    while i < n and text[i] in " \t\f\v\r\n":
        i += 1
    if i >= n or text[i] != "#":
        return None
    i = _skip_macro_ws_comments(text, i + 1)
    if not text.startswith("include", i) or (i + 7 < n and _is_ident_char(text[i + 7])):
        return None
    i = _skip_macro_ws_comments(text, i + 7)
    if i >= n or text[i] not in ('"', "<"):
        return None
    close = '"' if text[i] == '"' else ">"
    j = text.find(close, i + 1)
    if j < 0:
        return None
    return text[i + 1:j]


def _split_macro_call_args(toks: Sequence[object], open_idx: int) -> Tuple[Optional[int], List[List[object]]]:
    """给定 '(' 下标，返回 (匹配 ')' 下标或 None, 顶层逗号分隔的实参 token 列表)。"""

    n = len(toks)
    dp = 1
    db = 0
    dc = 0
    args: List[List[object]] = []
    cur: List[object] = []
    j = open_idx + 1
    while j < n:
        t = toks[j]
        txt = t.text  # type: ignore[attr-defined]
        if txt == "(":
            dp += 1
        elif txt == ")":
            dp -= 1
            if dp == 0:
                if cur or args:
                    args.append(cur)
                return j, args
        elif txt == "[":
            db += 1
        elif txt == "]":
            if db > 0:
                db -= 1
        elif txt == "{":
            dc += 1
        elif txt == "}":
            if dc > 0:
                dc -= 1
        elif txt == "," and dp == 1 and db == 0 and dc == 0:
            args.append(cur)
            cur = []
            j += 1
            continue
        cur.append(t)
        j += 1
    return None, []


def _iter_macro_calls(toks: Sequence[object], macro_names: Set[str]) -> List[Tuple[object, List[List[object]]]]:
    """在 token 序列中找 `MACRO_NAME(...)` 形态（含嵌套；只按名字+左括号识别）。"""

    out: List[Tuple[object, List[List[object]]]] = []
    n = len(toks)
    i = 0
    while i < n:
        t = toks[i]
        if (
            getattr(t, "kind", None) == "IDENT"
            and getattr(t, "text", None) in macro_names
            and i + 1 < n
            and getattr(toks[i + 1], "text", None) == "("
        ):
            close, args = _split_macro_call_args(toks, i + 1)
            if close is not None:
                out.append((t, args))
        i += 1
    return out


def _self_check(
    built: Sequence[BuiltFunction],
    header_source: str,
    coro_source: str,
    *,
    filename: str,
    source_basename: str,
    header_basename: str,
    enable_line: bool,
    source_identifiers: Set[str],
    legacy_param_names: bool,
) -> None:
    """生成后自检：任何不一致都抛 E4001；调用方保证不在自检前写文件。"""

    def fail(message: str) -> None:
        raise TranslationError([Diagnostic(
            "E4001", "生成后自检失败：" + message, filename, 1, 1,
        )])

    def find_seq(tokens: Sequence[Token], pat: Sequence[str], start: int = 0) -> int:
        if not pat:
            return start
        for i in range(max(0, start), len(tokens) - len(pat) + 1):
            ok = True
            for k, want in enumerate(pat):
                if tokens[i + k].text != want:
                    ok = False
                    break
            if ok:
                return i
        return -1

    def count_seq(tokens: Sequence[Token], pat: Sequence[str]) -> int:
        count = 0
        pos = 0
        while True:
            idx = find_seq(tokens, pat, pos)
            if idx < 0:
                return count
            count += 1
            pos = idx + 1

    def function_body(tokens: Sequence[Token], fname: str) -> Optional[List[Token]]:
        for idx, t in enumerate(tokens):
            if t.kind != "IDENT" or t.text != fname:
                continue
            if idx + 1 >= len(tokens) or tokens[idx + 1].text != "(":
                continue
            j = idx + 2
            depth = 0
            while j < len(tokens):
                if tokens[j].text == "(":
                    depth += 1
                elif tokens[j].text == ")":
                    if depth == 0:
                        break
                    depth -= 1
                j += 1
            if j + 1 < len(tokens) and tokens[j + 1].text == "{":
                depth = 1
                k = j + 2
                start = k
                while k < len(tokens) and depth > 0:
                    if tokens[k].text == "{":
                        depth += 1
                    elif tokens[k].text == "}":
                        depth -= 1
                    k += 1
                if depth == 0:
                    return list(tokens[start:k - 1])
        return None

    try:
        coro_tokens = Lexer(coro_source, "<generated:" + header_basename + ">").tokenize()
        header_tokens = Lexer(header_source, "<generated-header:" + header_basename + ">").tokenize()
    except TranslationError as exc:
        detail = exc.diagnostics[0].message if exc.diagnostics else str(exc)
        fail(f"生成输出无法重新词法分析（{detail}）")
        return

    # 1) 生成代码中不得残留活动的异步/标记关键字（注释/字符串/PP 不算）
    residual = set(ASYNC_KEYWORDS) | set(VAR_MARKERS)
    for toks, label in ((coro_tokens, ".coro"), (header_tokens, ".coro.h")):
        for t in toks:
            if t.kind == "IDENT" and t.text in residual:
                fail(f"{label} 中残留活动关键字 {t.text!r}（行 {t.line}）")

    # 2) includes / 头文件保护宏 / 字段
    expected_include = f'#include "{header_basename}"'
    if coro_source.splitlines()[0] != expected_include:
        fail(f".coro 第一行不是 {expected_include!r}")
    guard = _make_header_guard(header_basename)
    if not (guard.startswith("CTX_CO_") and _HEADER_GUARD_RE.match(guard)):
        fail(f"头文件保护宏不合法: {guard!r}")
    if not header_source.startswith(f"#ifndef {guard}\n#define {guard}\n"):
        fail("头文件保护宏 #ifndef/#define 缺失或顺序错误")
    if f"#endif // {guard}" not in header_source:
        fail("头文件保护宏 #endif 缺失")

    # 3) 符号唯一性与冲突
    all_symbols: List[str] = []
    for b in built:
        name = b.parsed.header.name
        for sym in (f"_co_{name}", f"_cocb_{name}", f"_coval_{name}"):
            all_symbols.append(sym)
            if sym in source_identifiers:
                fail(f"生成符号 {sym!r} 与源文件标识符冲突")
    if len(set(all_symbols)) != len(all_symbols):
        fail("生成符号存在重复")

    # 4) #line 合法性（只看重新词法分析得到的 PP token，避免把用户注释里的文本误判为指令）
    line_directives = 0
    for t in coro_tokens:
        if t.kind != "PP":
            continue
        stripped = t.text.lstrip()
        if not stripped.startswith("#line"):
            continue
        m = _LINE_DIRECTIVE_RE.match(t.text)
        if not m:
            fail(f"非法 #line 指令（.coro 行 {t.line}）: {t.text!r}")
            continue
        num = int(m.group(1))
        text = m.group(2)
        if num <= 0:
            fail(f"#line 行号必须 > 0（.coro 行 {t.line}）")
        if text != source_basename:
            fail(f"#line 文件名未按源 basename 转义/匹配（.coro 行 {t.line}）")
        line_directives += 1
    if enable_line and line_directives == 0:
        fail("启用 --line 但生成实现没有任何 #line 指令")

    # 5) 逐函数核对 step/label/end/提升变量
    for b in built:
        name = b.parsed.header.name
        plan = b.analysis.plan
        label_prefix = f"_ctxgen_label_{name}_"
        end_label = f"_ctxgen_end_{name}"
        cb_name = f"_cocb_{name}"
        co_name = "co" if legacy_param_names else "_ctxgen_co"

        # 定位 callback 定义体
        cb_index = -1
        for idx, t in enumerate(coro_tokens):
            if t.kind == "IDENT" and t.text == cb_name:
                if idx + 1 < len(coro_tokens) and coro_tokens[idx + 1].text == "(":
                    # 找到 ) 后的 {（定义）而不是 wrapper 中的调用
                    j = idx + 2
                    while j < len(coro_tokens) and coro_tokens[j].text != ")":
                        j += 1
                    if j + 1 < len(coro_tokens) and coro_tokens[j + 1].text == "{":
                        cb_index = idx
                        break
        if cb_index < 0:
            fail(f"找不到 {cb_name} 的 callback 定义")
            continue
        body_start = cb_index
        while body_start < len(coro_tokens) and coro_tokens[body_start].text != "{":
            body_start += 1
        depth = 1
        j = body_start + 1
        while j < len(coro_tokens) and depth > 0:
            if coro_tokens[j].text == "{":
                depth += 1
            elif coro_tokens[j].text == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth != 0:
            fail(f"{cb_name} 的 callback 花括号不配平")
            continue
        body = coro_tokens[body_start + 1:j]

        def at(i: int) -> Optional[Token]:
            if 0 <= i < len(body):
                return body[i]
            return None

        # case N: goto prefixN; 以及标签定义
        case_pairs: List[Tuple[int, str]] = []
        label_defs: List[str] = []
        label_refs: List[str] = []
        step_assigns: List[int] = []
        end_defs = 0
        end_gotos = 0
        for i, t in enumerate(body):
            if t.kind != "IDENT":
                continue
            if t.text == "case":
                n1 = at(i + 1)
                n2 = at(i + 2)
                n3 = at(i + 3)
                n4 = at(i + 4)
                n5 = at(i + 5)
                if (
                    n1 is not None and n1.kind == "NUMBER" and n1.text.isdigit()
                    and n2 is not None and n2.text == ":"
                    and n3 is not None and n3.text == "goto"
                    and n4 is not None and n4.kind == "IDENT"
                    and n4.text.startswith(label_prefix)
                    and n5 is not None and n5.text == ";"
                ):
                    case_pairs.append((int(n1.text), n4.text))
            if t.text.startswith(label_prefix):
                nxt = at(i + 1)
                if nxt is not None and nxt.text == ":":
                    label_defs.append(t.text)
                elif i > 0 and at(i - 1) is not None and at(i - 1).text == "goto":
                    label_refs.append(t.text)
                else:
                    fail(f"{cb_name} 中生成的标签 {t.text!r} 出现在非标签/非 goto 位置")
            if t.text == end_label:
                nxt = at(i + 1)
                if nxt is not None and nxt.text == ":":
                    end_defs += 1
                elif i > 0 and at(i - 1) is not None and at(i - 1).text == "goto":
                    end_gotos += 1
            if t.text == co_name:
                # co->step = N;
                if (
                    at(i + 1) is not None and at(i + 1).text == "->"
                    and at(i + 2) is not None and at(i + 2).text == "step"
                    and at(i + 3) is not None and at(i + 3).text == "="
                    and at(i + 4) is not None and at(i + 4).kind == "NUMBER"
                    and at(i + 4).text.isdigit()
                    and at(i + 5) is not None and at(i + 5).text == ";"
                ):
                    step_assigns.append(int(at(i + 4).text))

        expected_steps = list(range(1, plan.suspension_count + 1))
        expected_labels = [label_prefix + str(n) for n in expected_steps]
        case_steps = [n for n, _t in case_pairs]
        if sorted(case_steps) != expected_steps or len(set(case_steps)) != len(case_steps):
            fail(
                f"{name}: switch case 集合 {sorted(case_steps)} 与计划挂起数 "
                f"{plan.suspension_count}（应为 {expected_steps}）不一致"
            )
        for n, target in case_pairs:
            if target != label_prefix + str(n):
                fail(f"{name}: case {n} 指向错误标签 {target!r}")
        if sorted(label_defs) != sorted(expected_labels):
            fail(f"{name}: 恢复标签集合 {sorted(label_defs)} 与期望 {sorted(expected_labels)} 不一致")
        if len(label_defs) != len(set(label_defs)):
            fail(f"{name}: 存在重复的恢复标签")
        if sorted(label_refs) != sorted(expected_labels):
            fail(f"{name}: case goto 引用集合与恢复标签不一致")
        if sorted(step_assigns) != expected_steps:
            fail(
                f"{name}: co->step 赋值集合 {sorted(step_assigns)} 与期望 {expected_steps} 不一致"
            )
        if b.parsed.parser.has_user_return:
            if end_defs != 1 or end_gotos < 1:
                fail(f"{name}: 有用户 return 但结束标签 {end_label} 定义/引用不匹配")
        else:
            if end_defs != 0 or end_gotos != 0:
                fail(f"{name}: 无用户 return 却输出了结束标签 {end_label}")

        # -- clean/取消状态机自检（task-16） --------------------------------
        clean_scopes = plan.clean_scopes
        cancellable = [s for s in clean_scopes if s.has_suspend]
        step_switch_idx = find_seq(
            body, ["switch", "(", co_name, "->", "step", ")", "{"]
        )
        if cancellable:
            prefix = [
                "if", "(", co_name, "->", CLEAN_FIELD, "&", "0x8000", ")", "{",
                "switch", "(", co_name, "->", CLEAN_FIELD, "&", "0x7FFF", ")", "{",
            ]
            pidx = find_seq(body, prefix)
            if pidx < 0:
                fail(f"{name}: 缺少 clean 取消前缀（if(high) switch(ctx_clean_num & 0x7FFF)）")
            else:
                if step_switch_idx >= 0 and pidx > step_switch_idx:
                    fail(f"{name}: clean 取消前缀位于 step switch 之后")
                k = pidx + len(prefix)
                for sc in cancellable:
                    want = ["case", str(sc.id), ":", "goto", sc.label, ";"]
                    if find_seq(body, want, k) != k:
                        fail(f"{name}: clean prologue case 映射缺少/错误: case {sc.id} -> {sc.label}")
                    k += len(want)
                tail = ["default", ":", "return", "0", ";", "}", "}"]
                if find_seq(body, tail, k) != k:
                    fail(f"{name}: clean prologue default/return 0/结尾顺序错误")
                for sc in clean_scopes:
                    if not sc.has_suspend and find_seq(
                        body,
                        ["case", str(sc.id), ":", "goto", sc.label, ";"],
                        pidx,
                    ) >= 0:
                        fail(f"{name}: 非取消 scope id={sc.id} 不应出现在 clean prologue case 中")
        else:
            # 非 cancellable（无 scope 或仅无挂起 scope）：生成器不得在 callback 中生成
            # 对 ctx_clean_num 的访问/写入（prologue、结尾 store、早退冗余复位均不得生成）。
            # 注意：用户代码可以合法读取公开字段（如 target->ctx_clean_num）；用户源若出现
            # co/father 标识符，生成器已改用 _ctxgen_co/_ctxgen_father，因此
            # [co_name, ->, CLEAN_FIELD] 只可能来自生成器（注释也不算 token）。
            generated_clean_refs = [
                i for i in range(len(body) - 2)
                if body[i].text == co_name
                and body[i + 1].text == "->"
                and body[i + 2].text == CLEAN_FIELD
            ]
            if generated_clean_refs:
                first_ref = body[generated_clean_refs[0]]
                fail(
                    f"{name}: 无 has_suspend scope 的 callback 不应生成 "
                    f"{co_name}->{CLEAN_FIELD} 引用"
                    f"（prologue/结尾 store/早退复位；出现 {len(generated_clean_refs)} 次，"
                    f"首次行 {first_ref.line}）"
                )

        scope_tok_count = sum(1 for t in body if t.kind == "IDENT" and t.text == "_scope")
        clean_tok_count = sum(1 for t in body if t.kind == "IDENT" and t.text == "_clean")
        if scope_tok_count != len(clean_scopes) or clean_tok_count != len(clean_scopes):
            fail(
                f"{name}: 生成 _scope/_clean 宏块数量与计划清理点数不一致"
                f"（生成 {scope_tok_count}/{clean_tok_count}，计划 {len(clean_scopes)}）"
            )

        # 生成标签唯一性与引用闭合（step/end/clean/break/continue）
        gen_label_defs: Dict[str, int] = {}
        gen_label_refs: Set[str] = set()
        for i, t in enumerate(body):
            if t.kind != "IDENT" or not t.text.startswith("_ctxgen_"):
                continue
            nxt = at(i + 1)
            prev = at(i - 1)
            if nxt is not None and nxt.text == ":":
                if t.text in gen_label_defs:
                    fail(f"{name}: 生成标签 {t.text!r} 重复定义")
                gen_label_defs[t.text] = i
                if t.text.startswith("_ctxgen_label_") or t.text.startswith("_ctxgen_clean_") \
                        or t.text.startswith("_ctxgen_break_") or t.text.startswith("_ctxgen_continue_") \
                        or t.text == end_label:
                    if at(i + 2) is None or at(i + 2).text != ";":
                        fail(f"{name}: 生成标签 {t.text!r} 后缺少 ';'")
            elif prev is not None and prev.text == "goto" and (
                t.text.startswith("_ctxgen_label_")
                or t.text.startswith("_ctxgen_clean_")
                or t.text.startswith("_ctxgen_break_")
                or t.text.startswith("_ctxgen_continue_")
                or t.text == end_label
            ):
                gen_label_refs.add(t.text)
            elif t.text.startswith("_ctxgen_label_") or t.text.startswith("_ctxgen_clean_") \
                    or t.text.startswith("_ctxgen_break_") or t.text.startswith("_ctxgen_continue_"):
                fail(f"{name}: 生成标签 {t.text!r} 出现在非标签/非 goto 位置")
        for lab in sorted(gen_label_defs):
            if lab.startswith("_ctxgen_break_") or lab.startswith("_ctxgen_continue_"):
                if lab not in gen_label_refs:
                    fail(f"{name}: 生成的 break/continue 目标标签 {lab!r} 未被引用")
        for lab in sorted(gen_label_refs):
            if lab.startswith("_ctxgen_break_") or lab.startswith("_ctxgen_continue_"):
                if lab not in gen_label_defs:
                    fail(f"{name}: goto 引用了未定义的生成目标标签 {lab!r}")

        for sc in clean_scopes:
            assign_pat = ["_scope", "{", co_name, "->", CLEAN_FIELD, "=", str(sc.id), ";"]
            label_pat = ["_clean", "{", sc.label, ":", ";"]
            if sc.has_suspend:
                if count_seq(body, assign_pat) != 1:
                    fail(f"{name}: has_suspend scope id={sc.id} 的 ctx_clean_num=id 赋值缺失或重复")
                if count_seq(body, label_pat) != 1:
                    fail(f"{name}: clean label {sc.label} 未在正常 _clean 块起始定义")
                for i, t in enumerate(body):
                    if t.text != sc.label:
                        continue
                    if at(i + 1) is not None and at(i + 1).text == ":":
                        continue
                    if at(i - 1) is not None and at(i - 1).text == "goto":
                        continue
                    fail(f"{name}: clean 标签 {sc.label} 出现在非标签/非 goto 位置")
                if sc.parent_id:
                    parent = next((x for x in clean_scopes if x.id == sc.parent_id), None)
                    if parent is None or not parent.has_suspend:
                        fail(f"{name}: clean scope {sc.id} 的父 scope {sc.parent_id} 不是可取消 scope")
                    sibling_count = sum(
                        1 for x in cancellable
                        if x.parent_id == sc.parent_id
                    )
                    end_pat = [
                        "if", "(", co_name, "->", CLEAN_FIELD, "&", "0x8000", ")",
                        "goto", parent.label, ";", "else",
                        co_name, "->", CLEAN_FIELD, "=", str(parent.id), ";",
                    ]
                    if count_seq(body, end_pat) != sibling_count:
                        fail(f"{name}: 嵌套 clean scope {sc.id} 的 high-bit->父 label/else 恢复父 id 结尾错误")
                else:
                    top_count = sum(1 for x in cancellable if x.parent_id == 0)
                    end_pat = [
                        "if", "(", co_name, "->", CLEAN_FIELD, "&", "0x8000", ")", "{",
                        co_name, "->", CLEAN_FIELD, "=", "0x8000", ";",
                        "return", "0", ";", "}", "else",
                        co_name, "->", CLEAN_FIELD, "=", "0", ";",
                    ]
                    if count_seq(body, end_pat) != top_count:
                        fail(f"{name}: 顶层 clean scope {sc.id} 的 high-bit 置 0x8000/return 0/else 复位 0 结尾错误")
            else:
                if count_seq(body, assign_pat) != 0:
                    fail(f"{name}: 无挂起 scope id={sc.id} 不应写 ctx_clean_num 状态")
                if any(
                    t.text == sc.label and at(i + 1) is not None and at(i + 1).text == ":"
                    for i, t in enumerate(body)
                ):
                    fail(f"{name}: 无挂起 scope id={sc.id} 不应生成 clean label")
                if find_seq(body, ["case", str(sc.id), ":", "goto", sc.label, ";"], 0) >= 0:
                    fail(f"{name}: 无挂起 scope id={sc.id} 不应生成 prologue case")

        # wrapper 初始 ctx_clean_num = 0
        wrapper_body = function_body(coro_tokens, f"_co_{name}")
        if wrapper_body is None:
            fail(f"{name}: 找不到 _co_{name} 的 wrapper 定义")
        elif find_seq(
            wrapper_body, [co_name, "->", CLEAN_FIELD, "=", "0", ";"]
        ) < 0:
            fail(f"{name}: wrapper 缺少 {co_name}->{CLEAN_FIELD} = 0 初始化")
        # callback 正常结束不再生成有效 ctx_clean_num = 0（A5：仅保留注释行，与 step 复位
        # 注释同风格）；仍保留 father 收尾段检查，并核对结尾注释确实存在。
        footer_idx = find_seq(
            body, ["if", "(", co_name, "->", "father", "==", "NULL", ")", "{"]
        )
        reset_pat = [co_name, "->", CLEAN_FIELD, "=", "0", ";"]
        if footer_idx < 0:
            fail(f"{name}: callback 缺少正常结束 father 收尾段")
        else:
            if footer_idx >= len(reset_pat) and [
                t.text for t in body[footer_idx - len(reset_pat):footer_idx]
            ] == reset_pat:
                fail(f"{name}: callback 正常结束仍生成有效 ctx_clean_num = 0（应仅注释）")
            footer_comment = f"// {co_name}->{CLEAN_FIELD} = 0; // 复位清理状态"
            footer_pos = body[footer_idx].start
            if footer_comment not in coro_source[max(0, footer_pos - 500):footer_pos]:
                fail(f"{name}: callback 结尾缺少复位清理状态注释行（{footer_comment}）")

        # --line：每个 callback 至少一条 #line
        if enable_line:
            has_line = any(
                t.kind == "PP" and t.text.lstrip().startswith("#line") for t in body
            )
            if not has_line:
                fail(f"{name}: 启用 --line 但 callback 内没有 #line 指令")

        # 提升变量：字段存在 + 回调体中引用必须按作用域正确改写。
        # 允许局部声明前/作用域结束后对同名全局的合法引用（规格 8.1），因此按“源侧期望”
        # 核对数量：源中解析到该提升变量的 token 必须变成 _ctxgen_priv->name；源中未解析到
        # 该变量的同名 token（全局/成员/tag/标签/goto 目标）保持原样。这样既不误报全局引用，
        # 也能发现任何遗漏改写（bare 数量超出期望，或帧访问不足）。
        src_body_tokens = [
            t for t in b.parsed.parser.tokens
            if b.parsed.header.lbrace.start < t.start < b.parsed.header.rbrace.start
        ]
        fp_ref = b.parsed.parser
        for var in b.analysis.promoted_vars:
            assert var.specs is not None and var.declarator is not None
            field_text = _field_decl_text(var.specs, var.declarator) + ";"
            if field_text not in header_source:
                fail(f"{name}: 帧字段缺失: {field_text!r}")

            expected_rewritten = 0
            expected_bare = 0
            for si, st in enumerate(src_body_tokens):
                if st.kind != "IDENT" or st.text != var.name:
                    continue
                resolved = fp_ref.resolve_map.get(st.start)
                if resolved is var:
                    expected_rewritten += 1
                    continue
                if resolved is not None:
                    continue
                if st.start == var.token.start:
                    continue  # 提升变量的声明符本身已被字段/赋值替代
                sprev = src_body_tokens[si - 1].text if si > 0 else None
                snxt = src_body_tokens[si + 1].text if si + 1 < len(src_body_tokens) else None
                if sprev in (".", "->", "struct", "union", "enum"):
                    continue  # 成员名/tag 名不参与改写
                if var.name in fp_ref.user_labels_seen and (snxt == ":" or sprev == "goto"):
                    continue  # 标签/goto 目标独立命名空间
                expected_bare += 1

            rewritten_found = 0
            bare_found = 0
            for i, t in enumerate(body):
                if t.kind != "IDENT" or t.text != var.name:
                    continue
                prev = at(i - 1)
                prev2 = at(i - 2)
                nxt = at(i + 1)
                if prev is not None and prev.text == "->" and prev2 is not None and prev2.text == "_ctxgen_priv":
                    rewritten_found += 1
                    continue
                if prev is not None and prev.text in (".", "->"):
                    continue  # 用户结构体成员名（或 tag）不参与重写
                if prev is not None and prev.text in ("struct", "union", "enum"):
                    continue
                if var.name in fp_ref.user_labels_seen:
                    if nxt is not None and nxt.text == ":":
                        continue
                    if prev is not None and prev.text == "goto":
                        continue
                if b.parsed.header.storage == "static" and var.name == name:
                    # callback 顶部的 `(void)<fn>;` keep-alive 引用的是文件级 static 函数
                    # （位于用户局部声明之前），若提升局部/参数恰好与函数同名，不能把它
                    # 当成漏改写的局部引用。
                    p3 = at(i - 3)
                    p2 = at(i - 2)
                    if (
                        p3 is not None and p3.text == "("
                        and p2 is not None and p2.text == "void"
                        and prev is not None and prev.text == ")"
                        and nxt is not None and nxt.text == ";"
                    ):
                        continue
                bare_found += 1
            if rewritten_found < expected_rewritten:
                fail(
                    f"{name}: 提升变量 {var.name!r} 仅找到 {rewritten_found} 处 "
                    f"_ctxgen_priv->{var.name}，期望至少 {expected_rewritten} 处（存在未改写引用）"
                )
            if bare_found > expected_bare:
                fail(
                    f"{name}: 提升变量 {var.name!r} 在 callback 中多出 "
                    f"{bare_found - expected_bare} 处未改写为 _ctxgen_priv->{var.name} 的引用"
                )

        # _ctxgen_priv 若未使用必须补 (void)
        priv_count = sum(1 for t in body if t.kind == "IDENT" and t.text == "_ctxgen_priv")
        if priv_count < 2:
            fail(f"{name}: _ctxgen_priv 未使用但未生成 (void)_ctxgen_priv;")

        # 结构体/原型存在
        if f"struct _coval_{name} {{" not in header_source:
            fail(f"{name}: header 缺少 struct _coval_{name}")
        if b.prototype_source.strip() not in header_source:
            fail(f"{name}: header 缺少 _co_{name} 原型")


# ============================================================================
# 11. 顶层扫描与整体翻译流程
# ============================================================================

class _CoTranslator:
    def __init__(self, source: str, filename: str, enable_line: bool):
        self.filename = filename
        self.enable_line = enable_line
        self.raw_source = source
        self.source = normalize_source_text(source)
        self.lexer = Lexer(self.source, filename)
        self.tokens = self.lexer.tokenize()
        # async 函数体内的源注释随 callback 原样输出；函数体之外的源注释不复制。
        self.comments: List[Token] = list(self.lexer.comments)
        self.pp_depths: List[int] = []
        self.source_identifiers: Set[str] = set()
        self.ident_tokens: Dict[str, Token] = {}
        self.funcs: List[ParsedFunction] = []
        self.typedef_names: Set[str] = set()
        self.macro_defs: List[MacroDef] = []
        self.macro_defs_by_name: Dict[str, List[MacroDef]] = {}
        self.macro_events: Dict[str, List[Tuple[int, Optional[MacroDef]]]] = {}
        self.macro_undefs: List[Tuple[str, Token]] = []
        self.legacy_param_names = True
        self.source_basename = os.path.basename(filename)
        self.header_basename = _header_basename_for(filename)

    def _err(self, code: str, message: str, tok: Optional[Token] = None,
             **kw) -> TranslationError:
        return _make_error(self.filename, code, message, tok, **kw)

    # -- 预处理指令 --------------------------------------------------------
    def _scan_preprocessor(self) -> None:
        depth = 0
        depths: List[int] = []
        for tok in self.tokens:
            if tok.kind == "PP":
                ids = scan_pp_identifiers(tok.text)
                bad = [w for w in ids if w in ASYNC_KEYWORDS]
                if bad:
                    raise self._err(
                        "E3006",
                        f"预处理指令/宏定义中出现异步关键字 {bad[0]!r}；不支持宏展开，"
                        "请把 _async/_await/_await_static/_yield 从宏定义/指令中移除",
                        tok,
                    )
                clean_bad = [w for w in ids if w in CLEAN_KEYWORDS]
                if clean_bad:
                    raise self._err(
                        "E3006",
                        f"预处理指令/宏中出现 clean 关键字 {clean_bad[0]!r}（_scope/_clean）；"
                        "不支持在宏中隐藏清理关键字，请直接书写 _scope { ... } _clean { ... }",
                        tok,
                    )
                kw = pp_directive_keyword(tok.text)
                if kw in ("if", "ifdef", "ifndef"):
                    depth += 1
                elif kw == "endif":
                    if depth == 0:
                        raise self._err("E3006", "多余的 #endif（没有对应的 #if/#ifdef/#ifndef）", tok)
                    depth -= 1
                elif kw in ("else", "elif", "elifdef", "elifndef"):
                    if depth == 0:
                        raise self._err("E3006", f"#{kw} 没有对应的 #if/#ifdef/#ifndef", tok)
                depths.append(depth)
            else:
                depths.append(depth)
        if depth != 0:
            raise self._err(
                "E3006", f"条件编译指令未配平（文件结尾仍有 {depth} 层 #if 未 #endif）",
                self.tokens[-1] if self.tokens else None,
            )
        self.pp_depths = depths

    def _collect_identifiers(self) -> None:
        for tok in self.tokens:
            if tok.kind == "IDENT":
                self.source_identifiers.add(tok.text)
                self.ident_tokens.setdefault(tok.text, tok)
            elif tok.kind == "PP":
                for w in scan_pp_identifiers(tok.text):
                    self.source_identifiers.add(w)
                    self.ident_tokens.setdefault(w, tok)

    # -- 顶层扫描 ----------------------------------------------------------
    def _scan_top_level(self) -> None:
        tokens = self.tokens
        n = len(tokens)
        i = 0
        at_decl_start = True
        while i < n:
            tok = tokens[i]
            if tok.kind == "PP":
                i += 1
                continue
            if tok.text == "_async":
                if self.pp_depths[i] > 0:
                    raise self._err(
                        "E3001",
                        "_async 函数定义位于条件编译（#if/#ifdef）中，不支持；"
                        "请把 async 定义移出条件编译，或放到单独源文件",
                        tok,
                    )
                if not at_decl_start:
                    raise self._err(
                        "E3001",
                        "_async 必须是声明的首 token（形如 `_async 返回类型 函数名(...) {...}`）；"
                        "`static _async`、表达式/参数/函数指针中的 _async 均不支持",
                        tok,
                    )
                fp = FunctionParser(
                    tokens, self.source, self.filename, i,
                    typedef_names=self.typedef_names,
                )
                pf = fp.parse_definition()
                self.funcs.append(pf)
                i = pf.end_index + 1
                at_decl_start = True
                continue
            if tok.text == "{":
                depth = 1
                j = i + 1
                while j < n and depth > 0:
                    tj = tokens[j]
                    if tj.kind == "PP":
                        j += 1
                        continue
                    if tj.text == "{":
                        depth += 1
                    elif tj.text == "}":
                        depth -= 1
                    elif tj.text == "_async":
                        raise self._err(
                            "E3001",
                            "普通函数体/全局初始化器中出现了 _async；_async 只能用于文件顶层的函数定义",
                            tj,
                        )
                    elif tj.text in ("_await", "_await_static", "_yield"):
                        raise self._err(
                            "E3005",
                            f"{tj.text!r} 只能用于 _async 函数体；普通函数/全局初始化器不支持挂起",
                            tj,
                        )
                    j += 1
                if depth != 0:
                    raise self._err("E3004", "文件顶层的 '{' 未闭合", tok)
                i = j
                at_decl_start = True
                continue
            if tok.text in ("_await", "_await_static", "_yield"):
                raise self._err(
                    "E3005",
                    f"{tok.text!r} 只能用于 _async 函数体；普通函数/全局初始化器不支持挂起",
                    tok,
                )
            if tok.text == ";":
                at_decl_start = True
                i += 1
                continue
            if tok.text == "}":
                raise self._err("E3004", "文件顶层出现多余的 '}'", tok)
            at_decl_start = False
            i += 1

    # -- 文件内 typedef 名收集（P0-1 括号声明符 fail-closed） -----------------
    def _collect_typedef_names(self) -> None:
        """收集文件顶层 `typedef` 声明的类型名（过近似可接受；跳过花括号成员与函数体）。"""

        tokens = self.tokens
        n = len(tokens)
        names: Set[str] = set()
        i = 0
        while i < n:
            t = tokens[i]
            if t.kind == "PP":
                i += 1
                continue
            if t.text == "typedef":
                i = self._consume_typedef_decl(i + 1, names)
                continue
            if t.text == "{":
                depth = 1
                j = i + 1
                while j < n and depth > 0:
                    if tokens[j].text == "{":
                        depth += 1
                    elif tokens[j].text == "}":
                        depth -= 1
                    j += 1
                i = j
                continue
            i += 1
        self.typedef_names = names

    def _consume_typedef_decl(self, i: int, names: Set[str]) -> int:
        tokens = self.tokens
        n = len(tokens)
        type_seen = False
        # 1) 声明说明符：支持基础类型/限定符/存储类/具名或匿名 struct/union/enum/未知 typedef 名
        while i < n:
            t = tokens[i]
            if t.kind == "PP":
                i += 1
                continue
            w = t.text
            if w in ("struct", "union", "enum"):
                i += 1
                if i < n and tokens[i].kind == "IDENT" and tokens[i].text not in C_KEYWORDS:
                    i += 1
                if i < n and tokens[i].text == "{":
                    depth = 1
                    i += 1
                    while i < n and depth > 0:
                        if tokens[i].text == "{":
                            depth += 1
                        elif tokens[i].text == "}":
                            depth -= 1
                        i += 1
                type_seen = True
                continue
            if w in C_KEYWORDS:
                if (
                    w in TYPE_QUALIFIERS
                    or w in FUNDAMENTAL_KEYWORDS
                    or w in ("inline", "_Atomic", "_Noreturn", "_Alignas",
                             "_Thread_local", "static", "extern", "auto", "register")
                ):
                    if w in FUNDAMENTAL_KEYWORDS:
                        type_seen = True
                    i += 1
                    continue
                break
            if not type_seen:
                # 未知 typedef 名作为类型说明符
                type_seen = True
                i += 1
                continue
            break
        # 2) 声明符列表：按顶层 ',' 分割直到 ';'；只取声明名（括号/指针声明符也要取到名字）
        while i < n:
            t = tokens[i]
            if t.kind == "PP":
                i += 1
                continue
            if t.text == ";":
                i += 1
                break
            chunk: List[Token] = []
            depth = 0
            while i < n:
                t = tokens[i]
                if t.kind == "PP":
                    i += 1
                    continue
                if depth == 0 and t.text in (",", ";"):
                    break
                if t.text in ("(", "[", "{"):
                    depth += 1
                elif t.text in (")", "]", "}"):
                    depth -= 1
                chunk.append(t)
                i += 1
            name = self._typedef_declarator_name(chunk)
            if name:
                names.add(name)
            if i < n and tokens[i].text == ",":
                i += 1
                continue
            if i < n and tokens[i].text == ";":
                i += 1
            break
        return i

    def _typedef_declarator_name(self, chunk: Sequence[Token]) -> Optional[str]:
        if not chunk:
            return None
        if chunk[0].text == "(":
            depth = 1
            j = 1
            while j < len(chunk) and depth > 0:
                if chunk[j].text == "(":
                    depth += 1
                elif chunk[j].text == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            inner = chunk[1:j]
            return self._first_declarator_ident(inner)
        return self._first_declarator_ident(chunk)

    def _first_declarator_ident(self, toks: Sequence[Token]) -> Optional[str]:
        for k, t in enumerate(toks):
            if t.kind == "IDENT" and t.text not in C_KEYWORDS:
                prev = toks[k - 1].text if k > 0 else None
                if prev in ("struct", "union", "enum", ".", "->"):
                    continue
                return t.text
        return None

    # -- 文件内宏定义收集/活动性（P0-2/P1-1/P1-3） ---------------------------
    def _collect_macros(self) -> None:
        for tok in self.tokens:
            if tok.kind != "PP":
                continue
            kw = pp_directive_keyword(tok.text)
            if kw == "define":
                d = _parse_macro_define(tok)
                if d is not None:
                    self.macro_defs.append(d)
                    self.macro_defs_by_name.setdefault(d.name, []).append(d)
                    self.macro_events.setdefault(d.name, []).append((d.offset, d))
            elif kw == "undef":
                name = _parse_macro_undef(tok)
                if name:
                    self.macro_undefs.append((name, tok))
                    self.macro_events.setdefault(name, []).append((tok.start, None))
        for events in self.macro_events.values():
            events.sort(key=lambda pair: pair[0])

    def _active_macro_def(self, name: str, offset: int) -> Optional[MacroDef]:
        events = self.macro_events.get(name)
        if not events:
            return None
        active: Optional[MacroDef] = None
        for off, d in events:
            if off >= offset:
                break
            active = d
        return active

    def _check_macro_symbols(self) -> None:
        """P1-3：源文件宏不得定义/重命名/引用生成的协程入口符号。"""

        generated: Set[str] = set()
        for pf in self.funcs:
            n = pf.header.name
            generated.update({f"_co_{n}", f"_cocb_{n}", f"_coval_{n}"})
        if not generated:
            return
        for d in self.macro_defs:
            nonparam = d.body_idents - set(d.params_all())
            for sym in sorted(generated):
                if d.name == sym:
                    raise self._err(
                        "E3008",
                        f"源文件宏定义名 {d.name!r} 命中生成的协程符号 {sym!r}；"
                        "宏会静默重命名生成入口/回调/帧结构，请重命名宏",
                        d.token,
                    )
                if sym in nonparam:
                    raise self._err(
                        "E3008",
                        f"源文件宏 {d.name!r} 的替换体引用了生成符号 {sym!r}；"
                        "宏不得改写/重命名 _co_/_cocb_/_coval_ 生成符号，请重命名宏或改用 _start_async",
                        d.token,
                    )
        for name, tok in self.macro_undefs:
            if name in generated:
                raise self._err(
                    "E3008",
                    f"源文件 #undef {name!r} 操作了生成的协程符号；请勿在宏层操作生成符号",
                    tok,
                )

    def _check_template_macro_collisions(self) -> None:
        """task-10：源文件活动宏名不得与生成模板/运行时直接拼写的标识符冲突。

        生成 `.coro`/`.coro.h` 通常位于源文件末尾/顶部 include 处；宏在 include 生效点
        仍活动时会扩展生成代码中的同名 token（连 `co->father`、`co->step` 成员名与
        `ctx_mem_alloc` 调用也会被替换），无法安全改名，统一 E3008 fail-closed。

        按源文件 `#include` 定位生成 header/coro 的生效点（找不到时按文件末尾保守计），
        用 `#define/#undef` 事件判断使用点活动性：include 前 `#undef` 掉的宏不报错；
        `#include "co.h"`、字符串/注释、`#ifdef co` 条件判断不产生 #define 事件，不会误报。
        头文件里的 `#define` 不在源文件 token 中，仍属文档边界。
        """

        header_b = self.header_basename
        coro_b = _coro_basename_for(self.filename)
        header_offsets: List[int] = []
        coro_offsets: List[int] = []
        for tok in self.tokens:
            if tok.kind != "PP":
                continue
            inc = _pp_include_path(tok.text)
            if inc is None:
                continue
            base = os.path.basename(inc)
            if base == header_b:
                header_offsets.append(tok.start)
            elif base == coro_b:
                coro_offsets.append(tok.start)
        eof_pos = len(self.source) + 1
        check_points: List[Tuple[int, str, bool]] = []
        if header_offsets:
            check_points.extend((off, ".coro.h", False) for off in header_offsets)
        else:
            check_points.append((eof_pos, ".coro.h", True))
        if coro_offsets:
            check_points.extend((off, ".coro", False) for off in coro_offsets)
        else:
            check_points.append((eof_pos, ".coro", True))

        diags: List[Diagnostic] = []
        seen: Set[Tuple[str, int]] = set()
        # clean 模板字段/保留关键字的宏体引用：`#define MY_CLEAN ctx_clean_num` 这类别名
        # 会使用户宏展开触碰生成 clean 状态字段，保守 E3008（_scope/_clean 已在 PP 扫描
        # 阶段按 E3006 拒绝）。
        clean_template_names = {"ctx_clean_num", "_scope", "_clean"}
        for d in self.macro_defs:
            nonparam = d.body_idents - set(d.params_all())
            hits = sorted(nonparam & clean_template_names)
            if hits:
                diags.append(Diagnostic(
                    "E3008",
                    f"源文件宏 {d.name!r} 的替换体引用了 clean 模板标识符 {hits[0]!r}；"
                    "宏展开会触碰生成代码的 clean 状态字段/保留关键字，请重命名宏或移除该引用",
                    self.filename, d.token.line, d.token.column,
                ))
        for name in sorted(TEMPLATE_MACRO_SENSITIVE):
            events = self.macro_events.get(name)
            if not events:
                continue
            for pos, label, at_eof in check_points:
                active: Optional[MacroDef] = None
                for off, d in events:
                    if off >= pos:
                        break
                    active = d
                if active is None:
                    continue
                key = (name, active.offset)
                if key in seen:
                    break
                seen.add(key)
                where = (
                    f"生成 {label} 的 include 位置（源文件未显式 include，按文件末尾保守计）"
                    if at_eof
                    else f"生成 {label} 的 include 位置"
                )
                diags.append(Diagnostic(
                    "E3008",
                    f"源文件活动宏 {name!r} 会扩展生成模板/运行时标识符 {name!r}"
                    f"（在{where}仍生效）；宏展开会破坏生成的 C 代码"
                    "（如 co/father 形参、co->father/son/prv_data/step/flag_is_paused "
                    "字段、ctx_mem_*/ctx_coro_* API 等）。"
                    f"请在该 include 之前 #undef {name} 或重命名该宏",
                    self.filename, active.token.line, active.token.column,
                ))
                break
        if diags:
            diags.sort(key=lambda d: (d.line, d.column, d.code, d.message))
            raise TranslationError(diags)

    def _dangerous_params_at(self, name: str, asof: int) -> Set[str]:
        """计算在源位置 asof 时活动的宏定义集合下，宏 name 被 #/## 直接或间接使用的形参。

        按使用点取活动定义（处理 #define/#undef 顺序与宏重定义），避免把之后才出现的
        危险定义误算到当前调用上。
        """

        active: Dict[str, MacroDef] = {}
        for n in self.macro_defs_by_name:
            d = self._active_macro_def(n, asof)
            if d is not None and d.is_function_like:
                active[n] = d
        if name not in active:
            return set()
        dangerous: Dict[str, Set[str]] = {
            n: set(d.direct_dangerous) for n, d in active.items()
        }
        active_names = set(active)
        changed = True
        while changed:
            changed = False
            for n, d in active.items():
                for call_tok, args in _iter_macro_calls(d.body_tokens, active_names):
                    nname = call_tok.text  # type: ignore[attr-defined]
                    nd = active.get(nname)
                    if nd is None:
                        continue
                    n_danger = dangerous.get(nname, set())
                    if not n_danger:
                        continue
                    for j, arg in enumerate(args):
                        pname = nd.param_for_arg(j)
                        if pname is None or pname not in n_danger:
                            continue
                        arg_ids = {
                            t.text for t in arg
                            if getattr(t, "kind", None) == "IDENT"
                        }
                        for p in d.params_all():
                            if p in arg_ids and p not in dangerous[n]:
                                dangerous[n].add(p)
                                changed = True
        return dangerous.get(name, set())

    def _check_macro_hazards(self, analyses: Sequence[Tuple[ParsedFunction, FunctionAnalysis]]) -> None:
        """P0-2/P1-1：文件内宏与帧驻留局部/参数的交互检查（E3006）。

        * 宏替换体自由标识符命中帧名（参数/promoted 局部）→ 宏展开不会随提升改写而更新，
          可能绑定同名全局或编译失败；按使用位置的活动宏定义做传递闭包（覆盖宏链）。
        * 函数宏形参被 # / ## 直接或经宏链 stringize/paste，且调用实参引用帧驻留变量 →
          改写实参会改变字符串/记号内容；仅当实参确实会被改写（resolve_map 指向帧变量）才拒绝。
        头文件宏不在本文件 #define 集合中，无法检测；在文档声明边界。
        """

        if not self.macro_defs:
            return
        macro_names: Set[str] = set(self.macro_defs_by_name)
        diags: List[Diagnostic] = []
        seen: Set[Tuple[str, str, str, int]] = set()
        for pf, analysis in analyses:
            body_tokens = [
                t for t in self.tokens[pf.start_index:pf.end_index + 1]
                if pf.header.lbrace.start < t.start < pf.header.rbrace.start
            ]
            if not body_tokens:
                continue

            # P0-2：直接使用的宏 + 经宏链可达的活动定义，其自由标识符不得命中
            # **使用点词法可见**的 auto 局部/参数（不能只看已 promoted 的变量：宏体
            # 引用不会被普通 token 活跃性/地址分析看到，否则会形成“未提升→不检查→
            # 也不提升”的鸡生蛋缺口；块已结束的局部不误报，宏此时应绑定全局）。
            direct_uses = [
                t for t in body_tokens
                if t.kind == "IDENT" and t.text in macro_names
            ]
            for use_tok in direct_uses:
                visible_vars: Dict[str, VarInfo] = {
                    p.name: p for p in pf.parser.params
                }
                for var in pf.parser.locals_order:
                    if var.storage != "auto":
                        continue
                    if var.scope_start <= use_tok.start < var.scope_end:
                        visible_vars[var.name] = var
                if not visible_vars:
                    continue
                queue: List[Tuple[str, int, Token]] = [(use_tok.text, use_tok.start, use_tok)]
                visited: Set[str] = set()
                while queue:
                    mname, asof, origin = queue.pop(0)
                    if mname in visited:
                        continue
                    visited.add(mname)
                    d = self._active_macro_def(mname, asof)
                    if d is None:
                        continue
                    hit = d.free_idents & set(visible_vars)
                    for var in sorted(hit):
                        vinfo = visible_vars.get(var)
                        if vinfo is not None and vinfo.marker == "_var_local":
                            key = ("free-varlocal", d.name, var, origin.line)
                            if key in seen:
                                continue
                            seen.add(key)
                            diags.append(Diagnostic(
                                "E3007",
                                f"_var_local {var!r} 被源文件宏 {d.name!r} 的替换体自由引用"
                                f"（宏在 async 函数第 {origin.line} 行被使用，宏定义在第 {d.token.line} 行）；"
                                f"宏体不会随 _var_local 留栈改写更新，展开后可能绑定同名全局/跨挂起失效。"
                                f"请把该局部作为宏实参传入、展开宏，或改用 _var_frame/普通自动变量",
                                self.filename, vinfo.token.line, vinfo.token.column,
                            ))
                            continue
                        key = ("free", d.name, var, origin.line)
                        if key in seen:
                            continue
                        seen.add(key)
                        diags.append(Diagnostic(
                            "E3006",
                            f"源文件宏 {d.name!r} 的替换体自由引用了使用点可见的局部/参数 {var!r}"
                            f"（宏在 async 函数第 {origin.line} 行被使用）；翻译器看不到宏体内的变量使用，"
                            f"无法保证提升/改写一致，展开后可能绑定同名全局或跨挂起失效/编译失败。"
                            f"请把局部变量作为宏实参传入（例如将宏改为带参并传 {var}）或展开宏",
                            self.filename, d.token.line, d.token.column,
                        ))
                    pset = set(d.params_all())
                    for nxt_name in d.body_idents:
                        if nxt_name in macro_names and nxt_name not in pset and nxt_name not in visited:
                            queue.append((nxt_name, asof, origin))

            # P1-1：stringize/token-paste 形参 + 会被改写的帧驻留实参
            for call_tok, args in _iter_macro_calls(body_tokens, macro_names):
                d = self._active_macro_def(call_tok.text, call_tok.start)  # type: ignore[attr-defined]
                if d is None or not d.is_function_like:
                    continue
                dang = self._dangerous_params_at(d.name, call_tok.start)  # type: ignore[attr-defined]
                for j, arg in enumerate(args):
                    pname = d.param_for_arg(j)
                    if pname is None or pname not in dang:
                        continue
                    refs: Set[str] = set()
                    for t in arg:
                        start = getattr(t, "start", None)
                        if start is None:
                            continue
                        var = pf.parser.resolve_map.get(start)
                        if var is not None and (var.is_param or var.promoted):
                            refs.add(var.name)
                    for var in sorted(refs):
                        key = ("danger", d.name, pname, call_tok.line, var)  # type: ignore[attr-defined]
                        if key in seen:
                            continue
                        seen.add(key)
                        diags.append(Diagnostic(
                            "E3006",
                            f"源文件宏 {d.name!r} 的形参 {pname!r} 被 #/## 字符串化或记号粘贴"
                            f"（直接或经宏链）；async 函数第 {call_tok.line} 行调用时实参引用帧驻留变量 "  # type: ignore[attr-defined]
                            f"{var!r}，改写为 _ctxgen_priv->{var} 会改变字符串/记号内容。"
                            "请避免对帧驻留局部/参数使用该宏，或改用普通函数/先把值复制到临时变量",
                            self.filename, d.token.line, d.token.column,
                        ))

                # P1-1（高阶宏）：调用形如 `OUTER(..., M, ...)`，OUTER 的替换体又把某个
                # 形参当作宏名调用 `p(...)`，而传入的是带 #/## 的宏 M，且被字符串化/
                # 粘贴的位置绑定了外层实参中的帧驻留变量。覆盖 CALL(x, S) 这类间接
                # stringize 绕过；非 stringize 宏或未真正调用该宏名的 OUTER 不受影响。
                if d.is_function_like:
                    pset = set(d.params_all())
                    for bi, bt in enumerate(d.body_tokens):
                        if (
                            bt.kind != "IDENT"
                            or bt.text not in pset
                            or bi + 1 >= len(d.body_tokens)
                            or d.body_tokens[bi + 1].text != "("
                        ):
                            continue
                        close, inner_args = _split_macro_call_args(d.body_tokens, bi + 1)
                        if close is None or bt.text not in d.params:
                            continue
                        j_out = d.params.index(bt.text)
                        if j_out >= len(args):
                            continue
                        m_arg = args[j_out]
                        if (
                            len(m_arg) != 1
                            or getattr(m_arg[0], "kind", None) != "IDENT"
                        ):
                            continue
                        mname = m_arg[0].text  # type: ignore[attr-defined]
                        md = self._active_macro_def(mname, call_tok.start)  # type: ignore[attr-defined]
                        if md is None or not md.is_function_like:
                            continue
                        md_danger = self._dangerous_params_at(mname, call_tok.start)  # type: ignore[attr-defined]
                        if not md_danger:
                            continue
                        for k, inner_arg in enumerate(inner_args):
                            md_param = md.param_for_arg(k)
                            if md_param is None or md_param not in md_danger:
                                continue
                            inner_param_names = {
                                tok.text for tok in inner_arg
                                if getattr(tok, "kind", None) == "IDENT"
                                and tok.text in pset
                            }
                            refs: Set[str] = set()
                            for pname in inner_param_names:
                                if pname not in d.params:
                                    continue
                                q = d.params.index(pname)
                                if q >= len(args):
                                    continue
                                for tok in args[q]:
                                    start = getattr(tok, "start", None)
                                    if start is None:
                                        continue
                                    var = pf.parser.resolve_map.get(start)
                                    if var is not None and (var.is_param or var.promoted):
                                        refs.add(var.name)
                            for var in sorted(refs):
                                key = ("danger-ho", d.name, mname, call_tok.line, var)  # type: ignore[attr-defined]
                                if key in seen:
                                    continue
                                seen.add(key)
                                diags.append(Diagnostic(
                                    "E3006",
                                    f"源文件宏 {d.name!r} 把宏名 {mname!r} 传给形参 {bt.text!r} 并在替换体中"
                                    f"以 {mname}(...) 调用；其被 #/## 使用的形参 {md_param!r} 绑定到帧驻留变量 "
                                    f"{var!r}（async 函数第 {call_tok.line} 行），改写实参会改变字符串/记号内容。"  # type: ignore[attr-defined]
                                    "请避免对帧驻留局部/参数使用该高阶宏，或改用普通函数/直接调用非字符串化宏",
                                    self.filename, md.token.line, md.token.column,
                                ))
        if diags:
            diags.sort(key=lambda d: (d.line, d.column, d.code, d.message))
            raise TranslationError(diags)

    def _validate_conflicts(self) -> None:
        seen_names: Set[str] = set()
        for pf in self.funcs:
            name = pf.header.name
            if name in seen_names:
                raise self._err("E3008", f"重复的 _async 函数名: {name!r}", pf.header.name_tok)
            seen_names.add(name)
        # 只有“声明/定义”层面的同名标识符才与生成符号真正冲突；源文件里直接调用
        # `_co_root(NULL, NULL)` 启动协程是受支持的用法，不应误报（属性/夹具大量使用）。
        self._conflict_excluded, self._enum_constant_indices = self._compute_conflict_scope()
        self.declared_symbols: Set[str] = {
            w for w in self.source_identifiers if self._identifier_is_declared(w)
        }
        for pf in self.funcs:
            name = pf.header.name
            for sym in (f"_co_{name}", f"_cocb_{name}", f"_coval_{name}"):
                if sym in self.declared_symbols:
                    conflict_tok = self.ident_tokens.get(sym, pf.header.name_tok)
                    raise self._err(
                        "E3008",
                        f"async 函数 {name!r} 生成的符号 {sym!r} 与源文件已有标识符冲突"
                        f"（{conflict_tok.line}:{conflict_tok.column}）；请重命名该标识符或函数",
                        pf.header.name_tok,
                    )
        self._check_macro_symbols()
        self._check_template_macro_collisions()
        for word, tok in sorted(self.ident_tokens.items()):
            if word.startswith(RESERVED_PREFIX):
                raise self._err(
                    "E3008",
                    f"用户标识符/标签 {word!r} 使用了保留前缀 {RESERVED_PREFIX!r}；"
                    "该前缀保留给生成代码（_ctxgen_priv/_ctxgen_label_* 等）",
                    tok,
                )
            if word == CORETVAL_NAME:
                raise self._err(
                    "E3008",
                    f"用户标识符 {CORETVAL_NAME!r} 与生成的返回字段名冲突；请重命名",
                    tok,
                )

    def _compute_conflict_scope(self) -> Tuple[Set[int], Set[int]]:
        """计算不参与文件级生成符号冲突判定的 token 下标：

        * 普通（非 async）函数体/参数、顶层 struct/union/enum 成员体、顶层初始化器
          花括号内的 token 不属于“文件级声明或 async 函数内声明”，不参与冲突；
        * async 函数定义范围（含参数与 body）全部保留参与；
        * 顶层 enum 的枚举常量仍属于普通标识符命名空间，单独记录用于冲突判定。
        """

        tokens = self.tokens
        n = len(tokens)
        async_lbrace_starts = {pf.header.lbrace.start for pf in self.funcs}
        async_name_starts = {pf.header.name_tok.start for pf in self.funcs}
        excluded: Set[int] = set()
        enum_constants: Set[int] = set()
        i = 0
        while i < n:
            t = tokens[i]
            if t.kind == "PP":
                i += 1
                continue
            if t.text == "{":
                depth = 1
                j = i + 1
                while j < n and depth > 0:
                    if tokens[j].text == "{":
                        depth += 1
                    elif tokens[j].text == "}":
                        depth -= 1
                    j += 1
                if t.start not in async_lbrace_starts:
                    # 顶层 enum 定义：枚举常量是文件级普通标识符，需参与冲突判定。
                    is_enum = (
                        (i >= 1 and tokens[i - 1].text == "enum")
                        or (
                            i >= 2
                            and tokens[i - 1].kind == "IDENT"
                            and tokens[i - 2].text == "enum"
                        )
                    )
                    if is_enum:
                        depth_e = 0
                        for k in range(i + 1, j - 1):
                            tk = tokens[k]
                            if tk.text in ("(", "[", "{"):
                                depth_e += 1
                            elif tk.text in (")", "]", "}"):
                                depth_e -= 1
                            elif depth_e == 0 and tk.kind == "IDENT":
                                prev_t = tokens[k - 1].text if k > 0 else None
                                next_t = tokens[k + 1].text if k + 1 < n else None
                                if prev_t in ("{", ",") and next_t in (",", "}", "=", ":"):
                                    enum_constants.add(k)
                    excluded.update(range(i, j))
                i = j
                continue
            if t.text == "(":
                depth = 1
                j = i + 1
                while j < n and depth > 0:
                    if tokens[j].text == "(":
                        depth += 1
                    elif tokens[j].text == ")":
                        depth -= 1
                    j += 1
                close_idx = j - 1
                after = tokens[j] if j < n else None
                prev = tokens[i - 1] if i > 0 else None
                pprev = tokens[i - 2] if i > 1 else None
                is_non_async_func_params = (
                    prev is not None
                    and prev.kind == "IDENT"
                    and prev.text not in C_KEYWORDS
                    and prev.start not in async_name_starts
                    and prev.start not in async_lbrace_starts
                    and after is not None
                    and after.text in ("{", ";")
                    and pprev is not None
                    and (
                        pprev.text in _TYPEISH_KEYWORDS
                        or pprev.kind == "IDENT"
                        or pprev.text in ("*", "}")
                    )
                )
                if is_non_async_func_params:
                    # 普通函数（非 async）的参数名属于函数原型/局部作用域，不与文件级
                    # 生成符号冲突；async 函数的参数保留参与冲突判定。
                    excluded.update(range(i, close_idx + 1))
                    i = close_idx + 1
                    continue
                i += 1
                continue
            i += 1
        return excluded, enum_constants

    def _identifier_is_declared(self, word: str) -> bool:
        """判断源文件中是否存在对 word 的函数/变量声明（而非仅调用/引用）。"""

        tokens = self.tokens
        n = len(tokens)
        for pf in self.funcs:
            if pf.header.name == word:
                return True
            # async 函数的参数名必须是函数级唯一且不得与生成符号冲突（直接按解析结果判定）。
            for p in pf.header.params:
                if p.declarator.name == word:
                    return True
        decl_prev_kw = set(_TYPEISH_KEYWORDS) | {
            "static", "extern", "inline", "auto", "register", "typedef",
            "_Noreturn", "_Thread_local", "_Alignas", "_Atomic",
            "_var_local", "_var_frame",
        }
        non_type_keywords = {
            "return", "goto", "sizeof", "else", "case", "do", "while", "if",
            "for", "switch", "break", "continue", "default", "_Generic",
            "_Pragma", "asm", "__asm", "__asm__",
        }
        for i, t in enumerate(tokens):
            if t.kind != "IDENT" or t.text != word:
                continue
            if i in self._enum_constant_indices:
                return True
            if i in self._conflict_excluded:
                continue
            prev = tokens[i - 1] if i > 0 else None
            nxt = tokens[i + 1] if i + 1 < n else None
            if nxt is None:
                continue
            if prev is not None and prev.text in ("struct", "union", "enum"):
                if nxt.text == "{":
                    # 用户定义同名标签（struct _coval_foo { ... }）会与生成定义冲突；
                    # 仅类型引用（struct _coval_foo *p 等）是允许的。
                    return True
                continue
            if prev is not None and prev.text in (".", "->"):
                continue

            def prev_is_decl_context(p: Optional[Token]) -> bool:
                if p is None:
                    return False
                if p.text in decl_prev_kw or p.text in ("*", "}"):
                    return True
                if (
                    p.kind == "IDENT"
                    and p.text not in C_KEYWORDS
                    and p.text not in non_type_keywords
                ):
                    return True
                return False

            if nxt.text == "(":
                depth = 1
                j = i + 2
                while j < n:
                    if tokens[j].kind == "PP":
                        j += 1
                        continue
                    if tokens[j].text == "(":
                        depth += 1
                    elif tokens[j].text == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                after = tokens[j + 1] if j + 1 < n else None
                if after is not None and after.text in ("{", ";") and prev_is_decl_context(prev):
                    return True
                continue
            if nxt.text in (";", "=", ",", "["):
                if prev is not None and prev.text == ",":
                    # 多声明符（int a, _co_foo;）：回溯当前声明段找类型关键字；
                    # 函数调用实参 f(a, _co_foo) 位于括号内且无类型关键字，不误报。
                    j = i - 1
                    depth = 0
                    saw_type = False
                    while j >= 0:
                        tj = tokens[j]
                        if tj.kind == "PP":
                            j -= 1
                            continue
                        if tj.text in (")", "]", "}"):
                            depth += 1
                        elif tj.text in ("(", "[", "{"):
                            if depth == 0:
                                break
                            depth -= 1
                        elif depth == 0 and tj.text == ";":
                            break
                        if depth == 0 and tj.kind == "IDENT" and (
                            tj.text in _TYPEISH_KEYWORDS
                            or tj.text in ("static", "extern", "register", "auto", "typedef")
                        ):
                            saw_type = True
                            break
                        j -= 1
                    if saw_type:
                        return True
                    continue
                if prev_is_decl_context(prev):
                    return True
                continue
            if nxt.text == ")" and prev is not None and prev.text == "*":
                # 函数指针/括号声明符变量（如 void (*_co_foo)(void);）
                return True
        return False

    def _compute_param_names(self) -> None:
        tokens = self.tokens
        for pf in self.funcs:
            for t in tokens[pf.start_index:pf.end_index + 1]:
                if t.kind == "IDENT" and t.text in ("co", "father"):
                    self.legacy_param_names = False
                    return

    def _assemble(
        self,
        built: Sequence[BuiltFunction],
    ) -> Tuple[str, str]:
        guard = _make_header_guard(self.header_basename)
        hlines: List[str] = [
            f"#ifndef {guard}",
            f"#define {guard}",
            "",
            "// Auto-generated private data structures for async coroutines",
            "",
        ]
        for b in built:
            hlines.extend(b.struct_source.rstrip("\n").split("\n"))
            hlines.append("")
            hlines.extend(b.prototype_source.rstrip("\n").split("\n"))
            hlines.append("")
        hlines.append(f"#endif // {guard}")
        header_source = "\n".join(hlines) + "\n"

        clines: List[str] = [f'#include "{self.header_basename}"', ""]
        for b in built:
            clines.extend(b.metadata_source.rstrip("\n").split("\n"))
            clines.append("")
            clines.extend(b.callback_source.rstrip("\n").split("\n"))
            clines.append("")
            clines.extend(b.wrapper_source.rstrip("\n").split("\n"))
            clines.append("")
        coro_source = "\n".join(clines).rstrip("\n") + "\n"
        return coro_source, header_source

    def run(self) -> TranslationResult:
        try:
            self._scan_preprocessor()
            self._collect_identifiers()
            self._collect_typedef_names()
            self._collect_macros()
            self._scan_top_level()
            if not self.funcs:
                return TranslationResult(
                    source_name=self.filename,
                    functions=[],
                    coro_source=None,
                    header_source=None,
                    generated=False,
                )
            validate_basename_for_output(self.filename)
            self._validate_conflicts()
            self._compute_param_names()

            analyses: List[Tuple[ParsedFunction, FunctionAnalysis]] = [
                (pf, analyze_function(pf)) for pf in self.funcs
            ]
            self._check_macro_hazards(analyses)

            built: List[BuiltFunction] = []
            body_ranges = [
                (pf.header.lbrace.end, pf.header.rbrace.start) for pf in self.funcs
            ]
            body_comments: Dict[int, List[Token]] = {}
            for c in self.comments:
                owner: Optional[ParsedFunction] = None
                for pf, (lo, hi) in zip(self.funcs, body_ranges):
                    if lo <= c.start and c.end <= hi:
                        owner = pf
                        break
                if owner is not None:
                    body_comments.setdefault(id(owner), []).append(c)
                # 函数体之外的源注释（文件顶部、普通函数/main、签名等）不复制到生成物。
            for pf, analysis in analyses:
                emitter = _FunctionEmitter(
                    pf,
                    analysis,
                    source=self.source,
                    enable_line=self.enable_line,
                    source_basename=self.source_basename,
                    legacy_param_names=self.legacy_param_names,
                    comments=body_comments.get(id(pf), []),
                )
                built.append(emitter.build())

            coro_source, header_source = self._assemble(built)
            _self_check(
                built,
                header_source,
                coro_source,
                filename=self.filename,
                source_basename=self.source_basename,
                header_basename=self.header_basename,
                enable_line=self.enable_line,
                source_identifiers=self.declared_symbols,
                legacy_param_names=self.legacy_param_names,
            )
            return TranslationResult(
                source_name=self.filename,
                functions=[b.analysis.plan for b in built],
                coro_source=coro_source,
                header_source=header_source,
                generated=True,
            )
        except TranslationError:
            raise
        except Exception as exc:
            if os.environ.get("CO_TRANS_DEBUG"):
                traceback.print_exc(file=sys.stderr)
            raise _make_error(
                self.filename,
                "E4001",
                f"内部生成错误（未写出正常输出；失败毒化可能已/将写入 #error 输出）: "
                f"{type(exc).__name__}: {exc}",
                line=1, column=1,
            )


# ============================================================================
# 12. 公开 API 与 CLI
# ============================================================================

def translate_source(
    source: str,
    filename: str = "<memory>",
    *,
    enable_line: bool = False,
) -> TranslationResult:
    """翻译一段 C 源码，返回生成结果；绝不写文件。"""

    if not isinstance(source, str):
        raise TypeError("source 必须是 str")
    name = str(filename) if filename is not None else "<memory>"
    return _CoTranslator(source, name, enable_line).run()


def translate_file(
    input_path,
    *,
    enable_line: bool = False,
    check: bool = False,
) -> TranslationResult:
    """读取单个文件、翻译；`check=False` 时原子写入输出/清理陈旧输出。

    翻译阶段失败（E2xxx/E3xxx/E4xxx）且 `check=False` 时，在抛出原始 TranslationError 之前
    把 `.coro` 与 `.coro.h` 原子替换为毒化 `#error` 输出；读取/解码/输出冲突错误不毒化；
    `check=True` 全程只读（不写、不删、不毒化）。毒化写入失败时抛 TranslationError
    （原始诊断在前、E1001 在后），且事务回滚。
    """

    path = Path(input_path)
    check_output_conflicts([path])
    text = _read_text_file(path, what="源文件")
    try:
        result = translate_source(text, str(path), enable_line=enable_line)
    except TranslationError as exc:
        if check or not _should_poison_diagnostics(exc.diagnostics):
            raise
        # 失败毒化与成功输出共用同一原子事务实现（此处仅毒化项）；写入失败会带原始诊断+E1001。
        commit_results([], check=False, poisoned=[(path, list(exc.diagnostics))])
        raise
    if not check:
        commit_results([_FileTranslation(path, result)], check=False)
    return result


def process(input_file, enable_line: bool = False, **_ignored) -> TranslationResult:
    """兼容旧 `coro_build.py` 的 `process(input, enable_line)` 入口。

    新代码请优先使用 `translate_file` / `translate_source` / `main`。
    """

    return translate_file(input_file, enable_line=enable_line)


def _format_explain(result: TranslationResult) -> str:
    lines: List[str] = []
    if not result.functions:
        lines.append(f"== {result.source_name}: no _async functions ==")
        return "\n".join(lines)
    for plan in result.functions:
        lines.append(f"== function {plan.name} (line {plan.line}, returns {plan.return_type}) ==")
        lines.append("function: " + plan.name)
        lines.append("promoted: " + (", ".join(plan.promoted) if plan.promoted else "(none)"))
        lines.append(
            "var_local_safe: "
            + (", ".join(plan.liveness_safe_locals) if plan.liveness_safe_locals else "(none)")
        )
        lines.append("parameters: " + (", ".join(plan.parameters) if plan.parameters else "(none)"))
        lines.append(f"suspension_count: {plan.suspension_count}")
        lines.append("frame_fields:")
        for field_text in plan.frame_fields:
            lines.append("  - " + field_text)
        lines.append("steps:")
        if plan.steps:
            for st in plan.steps:
                if st.kind == "yield":
                    lines.append(f"  - step={st.step} kind=yield line={st.line} callee=(none)")
                else:
                    recv = st.receiver_name if st.receiver_name is not None else "(none)"
                    lines.append(
                        f"  - step={st.step} kind={st.kind} line={st.line} "
                        f"callee={st.callee} receiver={recv}"
                    )
        else:
            lines.append("  (none)")
        lines.append("clean_scopes:")
        if plan.clean_scopes:
            for sc in plan.clean_scopes:
                forced = ",".join(sc.forced_promoted) if sc.forced_promoted else "(none)"
                lines.append(
                    f"  - id={sc.id} path={sc.path} label={sc.label} parent={sc.parent_id} "
                    f"line={sc.line} column={sc.column} "
                    f"has_suspend={'true' if sc.has_suspend else 'false'} "
                    f"forced_promoted={forced}"
                )
        else:
            lines.append("  (none)")
        lines.append(
            "used_conservative_analysis: " + ("true" if plan.used_conservative_analysis else "false")
        )
    return "\n".join(lines)


def _print_diagnostics(diags: Sequence[Diagnostic], source_cache: Dict[str, str]) -> None:
    for d in diags:
        sys.stderr.write(
            f"{d.file}:{d.line}:{d.column}: {d.severity} [{d.code}]: {d.message}\n"
        )
        text = source_cache.get(d.file)
        if text is not None:
            src_lines = text.splitlines()
            if 1 <= d.line <= len(src_lines):
                sys.stderr.write("    " + src_lines[d.line - 1].rstrip() + "\n")


def _reconfigure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _emit_explain(translations: Sequence[_FileTranslation]) -> None:
    for item in translations:
        print(_format_explain(item.result))


def _emit_success(
    translations: Sequence[_FileTranslation],
    *,
    args,
    list_mode: bool,
    failed: int = 0,
    poisoned: int = 0,
) -> None:
    if args.explain:
        _emit_explain(translations)
    if args.quiet:
        return
    if not list_mode:
        if not translations:
            return
        if failed:
            # 单文件翻译失败：stdout 保持为空（毒化已写入；诊断在 stderr）。
            return
        item = translations[0]
        if args.check:
            print(f"Checked: {item.source}")
            return
        if item.result.generated:
            coro, header = output_paths(item.source)
            print(f"Generated: {coro}")
            print(f"Generated: {header}")
        else:
            print(f"No async functions: {item.source}")
        return

    for item in translations:
        if item.result.generated and not args.check:
            coro, header = output_paths(item.source)
            print(f"Generated: {coro}")
            print(f"Generated: {header}")
        elif not item.result.generated and not args.check:
            print(f"No async functions: {item.source}")
    generated = sum(1 for item in translations if item.result.generated)
    no_async = len(translations) - generated
    if args.check:
        if failed:
            print(
                f"Checked: {len(translations) + failed} file(s), "
                f"{len(translations)} ok, {failed} failed (read-only; no files written)"
            )
        else:
            print(
                f"Checked: {len(translations)} file(s), {generated} with _async, "
                f"{no_async} without _async"
            )
    else:
        if failed:
            print(
                f"Summary: {len(translations) + failed} file(s), {generated} generated, "
                f"{no_async} no async, {failed} failed, {poisoned} poisoned"
            )
        else:
            print(
                f"Summary: {len(translations)} file(s), {generated} generated, "
                f"{no_async} no async, 0 failed"
            )


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 入口：返回退出码（0 成功；1 翻译/校验/IO 错误；2 用法错误）。"""

    _reconfigure_stdio()
    parser = argparse.ArgumentParser(
        prog="co_trans.py",
        description="Translate C _async coroutine functions into ctx state-machine code (template V2.2).",
    )
    parser.add_argument("input", nargs="?", help="single input C source file")
    parser.add_argument("-L", "--list", dest="list_path", metavar="LIST",
                        help="list file of input C sources (UTF-8; relative to list dir)")
    parser.add_argument("--line", action="store_true",
                        help="emit #line directives mapping generated code to original source lines")
    parser.add_argument("--check", action="store_true",
                        help="analyze/generate/self-check only; write nothing, clean nothing")
    parser.add_argument("--explain", action="store_true",
                        help="print analysis summary (promoted locals, steps, var_local checks) to stdout")
    parser.add_argument("--quiet", action="store_true",
                        help="suppress success output (errors still go to stderr)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            return code
        return 2
    if (args.input is None) == (args.list_path is None):
        parser.print_usage(sys.stderr)
        print(
            "co_trans.py: error: 必须且只能指定单个输入文件或 -L LIST 之一",
            file=sys.stderr,
        )
        return 2

    list_mode = args.list_path is not None
    source_cache: Dict[str, str] = {}
    translations: List[_FileTranslation] = []
    errors: List[Diagnostic] = []
    poisoned: List[Tuple[Path, Sequence[Diagnostic]]] = []
    failed_sources: List[Path] = []
    nonpoison_failure = False
    list_path: Optional[Path] = None
    try:
        if list_mode:
            list_path = Path(args.list_path)
            sources = read_path_list(list_path)
            try:
                list_text = _read_text_file(list_path, what="列表文件")
                source_cache[str(list_path)] = list_text
                source_cache[os.path.abspath(str(list_path))] = list_text
            except TranslationError:
                pass
        else:
            sources = [Path(args.input)]

        check_output_conflicts(sources, list_path=list_path)

        for src in sources:
            try:
                text = _read_text_file(src, what="源文件")
            except TranslationError as exc:
                errors.extend(exc.diagnostics)
                continue
            source_cache[str(src)] = text
            source_cache[os.path.abspath(str(src))] = text

        # 读取/解码阶段失败：保持旧行为，不写任何输出、也不毒化（--check 同样只读）。
        if errors:
            _print_diagnostics(errors, source_cache)
            return 1

        for src in sources:
            text = source_cache[str(src)]
            try:
                result = translate_source(text, str(src), enable_line=args.line)
            except TranslationError as exc:
                errors.extend(exc.diagnostics)
                failed_sources.append(src)
                if _should_poison_diagnostics(exc.diagnostics):
                    poisoned.append((src, list(exc.diagnostics)))
                else:
                    nonpoison_failure = True
                continue
            translations.append(_FileTranslation(src, result))

        if errors:
            # --check 失败：不写、不删、不毒化，stdout 不打印 Generated/摘要。
            if args.check:
                _print_diagnostics(errors, source_cache)
                return 1
            if nonpoison_failure:
                # 极少数 translate_source 抛 E1xxx 的情形：不毒化，也不提交任何成功项。
                _print_diagnostics(errors, source_cache)
                return 1
            # 成功项（含无 async 的陈旧清理）与失败项毒化输出作为同一原子事务提交；
            # 提交失败会抛 TranslationError（原始诊断 + E1001），由外层统一打印并 exit 1。
            commit_results(translations, check=False, poisoned=poisoned)
            _print_diagnostics(errors, source_cache)
            if list_mode:
                _emit_success(
                    translations,
                    args=args,
                    list_mode=True,
                    failed=len(failed_sources),
                    poisoned=len(poisoned),
                )
            return 1

        commit_results(translations, check=args.check)
    except TranslationError as exc:
        _print_diagnostics(exc.diagnostics, source_cache)
        return 1
    except OSError as exc:
        print(f"co_trans.py: error [E1001]: 文件操作失败: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # pragma: no cover - 防御性兜底
        if os.environ.get("CO_TRANS_DEBUG"):
            traceback.print_exc(file=sys.stderr)
        print(
            f"co_trans.py: internal error: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    _emit_success(translations, args=args, list_mode=list_mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
