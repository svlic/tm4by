# 0008：caption 文字键与首对 start/end 提取

## 状态

已接受。适用于可选启用的 caption 文字去重。

## 背景

原实现只用图片 pHash 和视频 SHA-256 判断重复。相同的业务内容可能换图、换压缩或重新上传，
媒体 Hash 不同但 caption 中的标题/标识相同，仍会被当成新的 ONESHOT。

使用方希望自己提供 start 和 end 文本 pattern，从 caption 中提取一段文字参与重复判断。
原业务没有定义 pattern 语法、提取顺序、规范化方式，也没有定义文字命中后与 DOWN/UP/REPEAT 的关系。

## 决策

- 配置 `T4BY_CAPTION_START` / `T4BY_CAPTION_END`，值为 Python 正则；两者必须同时设置。都不设置时关闭该能力。
  不隐式添加正则 flags；需要多行锚点时由 pattern 自己写 `(?m)`。
- 对整组消息合并后的文本，先找第一个 start 匹配，再从该匹配结束位置找第一个 end 匹配，取两者之间的文字。
  end 必须在 start 之后；end 在 start 之前不算同一对。
- 提取后删除所有 Unicode 空白、软连字符、零宽空格、字连接符（U+2060）和 BOM，再做 NFC 规范化；空结果不产生键。
- 文字键格式为 `text:sha256:<UTF-8 摘要>`，与媒体 Hash 一样写入成功历史索引，并参与：
  - DOWN > UP > REPEAT > ONESHOT 路由；
  - 人工操作的递归扩散；
  - UP 连通集合的合并与拆分。
- 文字键不进入 UP 展示媒体列表，也不改变展示签名中的媒体顺序；它只影响成员关系与路由。
- 已有记录不回填文字键，避免在未确认 pattern 语义时重写历史分类；从启用后到达的记录开始生效。

## 替代方案

- 把 pattern 当字面量：无法表达空白、行首等常见边界，不采用。
- 取全文中第一个 start 和第一个 end（不要求 end 在 start 后）：可能提取出反向区间或空内容，不采用。
- 将连续空白折叠为一个空格：仍会漏掉有空格和无空格的同一内容，不采用。
- 文字只触发 REPEAT、不参与 UP/DOWN：更窄，但会让同一去重键在 DOWN/UP 历史中失去一致性；
  当前选择与媒体 Hash 同语义，若业务确认只要 REPEAT 可另行收窄。

## 后果与局限

- 文字键由使用方 pattern 决定；过宽的模式会把普通文案当成同一内容，造成 REPEAT、UP 或 DOWN 的连锁命中。
- `AB` 和 `A B` 会命中同一文字键；标点和大小写仍参与判重。
- 修改 pattern 或规范化规则不会重算历史文字键；历史记录只保留当时产生的键。
- 文字键和媒体 Hash 共用索引表，表名 `media_hashes` 是历史名称，实际保存全部去重键。

## 代码相对链接

[文字提取与路由](../../src/tp4by/engine.py)、[配置解析](../../src/tp4by/config.py)、[全键索引与记录加载](../../src/tp4by/storage.py)。

## 验证

[引擎回归](../../tests/test_engine.py)覆盖首对 start/end、NFC 与空白、缺 pattern、文字触发 REPEAT/UP/DOWN，
以及文字键与媒体展示分离；[配置回归](../../tests/test_config.py)覆盖同时设置与非法正则。
