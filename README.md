# EXP3 表情整理器

这个社区插件的目标是把新导入 Live2D 模型目录里的表情资源整理成当前项目可直接消费的形态，重点处理三件事：

1. 确保模型目录下存在统一的表情目录，并把所有 .exp3.json 归集进去；如果模型里已经有 Expressions 或 expression(s) 目录，就沿用它的实际名称。
2. 把文件名包含“水印”的表情参数追加到其他表情文件的 Parameters 中。
3. 重建 .model3.json 里的 Expressions 数组，并把首项复制到数组末尾，行为对齐现有模型示例。

## 放置位置

插件本体位于下列目录：

- live-2d/plugins/community/exp3-model-processor/metadata.json
- live-2d/plugins/community/exp3-model-processor/plugin_config.json
- live-2d/plugins/community/exp3-model-processor/index.py

这是一个标准 community 插件，不再依赖额外的 test_plugin 宿主扫描改动。

## 运行时机

插件使用 Python 插件桥接机制，入口类是 Exp3ModelProcessorPlugin。

- on_start 触发一次全量扫描。
- 是否自动执行由 plugin_config.json 里的 auto_run_on_start 控制。
- enabled 为 false 时，插件管理器会直接跳过加载。
- 这是一次性任务插件：当用户在前端点击启用并保存后，下一次启动程序时会执行一轮，结束后自动把 plugin_config.json 里的 enabled 写回 false。

本实现没有加入文件监听，也不会常驻轮询。第一版只做“启用插件后，在应用启动时跑一轮”。

## 目录扫描规则

默认扫描根目录是 live-2d/2D。插件会遍历 2D 下的一级子目录，并把每个子目录当作一个模型目录处理。

在单个模型目录内，处理顺序是：

1. 查找名字大小写不敏感匹配 expression 或 expressions 的子目录；如果存在，就沿用其中一个实际目录名作为目标目录；如果不存在，则按需创建一个默认的 expressions 目录。
2. 把模型根目录和这些目录中的所有 .exp3.json 统一移动到目标表情目录。
3. 重新收集目标表情目录内的全部 .exp3.json 和模型根目录内的 .model3.json。
4. 如存在水印表情，则先执行 Parameters 合并。
5. 最后重建每个 .model3.json 的 FileReferences.Expressions。

## 水印合并规则

“水印文件”的判定规则是文件名包含配置项 watermark_keyword，默认值是“水印”。

如果检测到一个或多个水印表情文件：

1. 读取它们的 Parameters 数组。
2. 把所有 donor 参数去重后汇总。
3. 将这些 donor 参数追加到其他非水印表情文件的 Parameters 中。
4. 追加时做内容级去重，所以重复运行不会无限叠加。

按当前需求，水印表情文件本身不会被删除，也会保留在最终的 Expressions 列表中。

## Expressions 重建规则

插件不会增量修补旧的 Expressions，而是直接重建：

1. 扫描模型目录下目标表情目录内当前存在的所有 .exp3.json。
2. 为每个文件生成一个对象：

   {
     "Name": "文件名去掉 .exp3.json 后的部分",
    "File": "实际表情目录名/原始文件名.exp3.json"
   }

3. 把整个数组插入到 FileReferences 中，并尽量放在 DisplayInfo 后面。
4. 如果至少有一个表情项，则把数组首项再复制一遍追加到末尾。

最后一步是为了贴合当前项目已有模型的写法，尤其是霍霍模型里“首项重复到尾部”的结构。

## 冲突处理策略

当待归集的 .exp3.json 与目标表情目录中已有同名文件内容不同的时候，默认策略是 rename。

rename 的行为是：

1. 不覆盖目标表情目录中现有的同名文件。
2. 把待移动文件改名为 文件名__来源目录.exp3.json 后再存入目标表情目录。
3. 如果新名字仍然冲突，则继续追加序号。

这样可以同时满足“统一归集到目标表情目录”和“避免误覆盖用户已有文件”两个目标。

## 幂等性设计

这版代码按“允许重复运行”来写，关键保护点如下：

- 已经在目标表情目录中的 .exp3.json 不会重复移动。
- 同内容重复文件只会删除子目录副本，不会重复生成多个副本。
- 水印 Parameters 合并前会按完整 JSON 内容去重。
- Expressions 每次都整体重建，所以不会因为重复运行而越来越长。
- model3 和 exp3 写回采用稳定缩进格式，第二次运行如果结果不变，就不会重复写文件。
- 插件会把每个模型目录的处理结果和目录指纹记录到状态文件中，下次启动时如果目录未变化，就直接跳过该模型。

## 备份与报告

如果 create_backup=true，插件会在插件目录下的 backups/时间戳/ 中保存改写前的文件副本，目录结构尽量保持和 live-2d 下的原始相对路径一致。

插件还会在插件目录下维护一个状态文件，默认路径是：

- live-2d/plugins/community/exp3-model-processor/processed_models.json

这个文件会记录：

- 哪些模型目录已经处理过
- 每个模型目录最近一次处理后的指纹
- 最近一次处理时间
- 处理状态是 processed 还是 failed

只要目录指纹没变化，下一次运行时就会直接跳过该模型。

每次运行后，插件还会生成一份 Markdown 报告，默认路径是：

- live-2d/plugins/community/exp3-model-processor/last_run.md

报告会记录：

- 哪些模型目录被扫描
- 哪些表情文件被移动、重命名或去重删除
- 哪些表情文件被追加了水印参数
- 哪些 .model3.json 被更新为实际表情目录的相对路径引用
- 处理过程中出现的警告和错误

## 当前范围

这一版只处理下列内容：

- live-2d/2D 下一级模型目录
- .exp3.json
- .model3.json

这一版不会处理：

- motions、textures、physics 等其他资源
- Git 提交流程
- 文件监听与自动处理新增目录
- 跨目录共享表情资源的特殊模型结构

## 配置说明

plugin_config.json 中当前可调字段：

- enabled: 一次性启动开关。前端启用后，插件跑完一轮会自动改回 false
- auto_run_on_start: 启用后是否在启动时自动执行
- models_root: 要扫描的模型根目录，默认 2D
- watermark_keyword: 水印关键字，默认 水印
- expression_dir_names: 要识别为表情目录来源的目录名列表，逗号分隔，目录实际名称大小写会被保留
- append_first_expression_to_tail: 是否把首个表情复制到数组尾部
- keep_watermark_expression: 是否保留水印表情本身在 Expressions 中
- create_backup: 是否在改写前生成备份
- backup_dir: 备份目录
- skip_processed_models: 是否跳过已处理且目录未变化的模型
- state_file: 已处理模型状态文件路径
- overwrite_conflict_policy: 同名冲突策略，支持 rename、skip、overwrite
- report_path: 运行报告输出路径

## 代码阅读顺序

如果你要快速理解实现，建议按这个顺序看：

1. index.py 里的 on_start
2. _process_all_models
3. _process_model_dir
4. _flatten_expression_dir
5. _collect_watermark_parameters 和 _merge_watermark_parameters
6. _build_expression_entries 和 _update_model_file

这样可以直接顺着“启动 -> 扫描目录 -> 整理表情 -> 合并水印 -> 重建 model3”的主流程读下来。