# Timeline 36：日语歌声 ASR「可搜度 × 时间」极简评测

本目录只提供**测试歌曲与短歌词指纹、正式歌词来源、评分工具**；不规定模型或 Windows 运行流程，也不修改生产配置。

## 最小样本

**第一轮只测 4 首**，用于快速淘汰明显不合适的模型。如果成绩相近，再增加 4 首，共 8 首。小样本是人为选择的困难例子，不能推断模型总体的歌曲识别错误率。

| 阶段 | 切片 ID | 歌名 - 原曲署名 | 样本类型 | 官方/正式歌词 |
|---|---|---|---|---|
| 1 | V1-0109 | 渋谷川 - ゆいちゃんず(欅坂46) | 整段失效 | [歌ネット](https://api.uta-net.com/song/205636/) |
| 1 | V1-0114 | W-KEYAKIZAKAの詩 - 欅＆けやき坂組(欅坂46) | 整段失效 | [歌ネット](https://www.uta-net.com/song/227213/) |
| 1 | V1-0092 | 群青 - YOASOBI | 部分乱码仍有歌词 | [歌ネット](https://www.uta-net.com/song/290004/) |
| 1 | V1-0064 | くだらないの中に - 星野源 | 正常/改善对照 | [歌ネット](https://www.uta-net.com/song/109570/) |
| 2 | V1-0149 | Family Song - 星野源 | 整段失效 | [歌ネット](https://www.uta-net.com/song/234134/) |
| 2 | V1-0013 | 空の青さを知る人よ - あいみょん | 严重乱码 | [歌ネット](https://www.uta-net.com/song/274155/) |
| 2 | V1-0046 | 今すぐKiss Me - LINDBERG | 英文循环仍有歌词 | [歌ネット](https://www.uta-net.com/song/731/) |
| 2 | V1-0058 | 蛍 - サザンオールスターズ | 短切片对照 | [歌手官方歌词](https://southernallstars.jp/lyrics/detail/527/) |

**cases.json** 含准确 video_id、短歌词指纹、来源和类别。这里仅提供短指纹与完整歌词网页链接，不转载完整受版权保护的歌词。

## 判断“能搜”还是“搜不了”

推荐使用真正的**ASR-only 歌词搜索**作为正式判断，整套模型使用相同搜索器及相同查询预算。搜索器只能看到该模型 ASR 原文，**不能看到本目录的歌名、歌词指纹、标准答案、评论或其他模型输出**。事后再对照正确答案登记：

- 正确歌曲排名第 1：rank = 1，可搜度 1.0
- 正确歌曲排名第 2 或 3：rank = 2 或 3，可搜度 0.5
- 正确歌曲没有进入前 3，或 ASR 完全不能提供线索：rank = 0，可搜度 0

报告每个模型的 Top-1、Top-3 命中数量。重复歌词**不自动判错**：即便包含乱码，只要 ASR 剩余内容确实搜得到就正常给分。

**可选离线代理：** 如果本地暂时没有歌词搜索器，用 score.py 的 proxy 模式和 cases.json 内两段歌词指纹做模糊匹配，只能判断“保留了多少可能可搜的歌词线索”；它不是搜索命中率，**不得冒充真实搜索准确率**。误报/漏报都可能存在。

## 时间与可搜度权重

每个模型每首歌曲记录 seconds；所有候选的时间口径必须一致（例如只计 ASR 墙钟秒数）。

- Q：各首歌可搜度的等权平均（0～1）
- S：各首歌“同一切片最快模型耗时 / 当前模型耗时”的平均（0～1）
- 总分 = 100 × (可搜度权重 × Q + 时间权重 × S)

命令行自由调整权重，例如 0.8/0.2 或 0.7/0.3。评分按综合分从高到低排序，同分优先 Q 更高，再按总耗时更少。这里的权重是**可修改示例，不是强制标准**。

## Windows 上最简使用

score.py 仅依赖 Python 标准库，和 cases.json 放在同一目录：

~~~powershell
# 第一轮：生成 4 首测试的空 CSV。生成模板会覆盖目标文件，请勿覆盖已有成绩！
python score.py --stage 1 --init-template --models modelA,modelB --input results_4.csv

# 本地填完实际歌词检索排名和耗时后评分
python score.py --stage 1 --mode live --input results_4.csv --quality-weight 0.8 --time-weight 0.2

# 若有各模型原始 ASR txt 和耗时，可用离线歌词指纹做快速代理预筛
python score.py --stage 1 --mode proxy --input results_4.csv

# 第一轮难以拉开差距，再生成 8 首的新模板
python score.py --stage 2 --init-template --models modelA,modelB --input results_8.csv
python score.py --stage 2 --mode live --input results_8.csv --quality-weight 0.7 --time-weight 0.3
~~~

CSV 列：**model,clip_id,seconds,rank,transcript_path**。其中 seconds > 0；实际搜索名次 rank 只填 0/1/2/3；proxy 模式则须填 transcript_path（路径相对 CSV 文件所在目录）和 seconds。任何候选缺少本阶段歌曲则报错，避免不同模型对不同样本数算平均分。

### 重要限制

这是轻量排名工具，**4 首只能初筛**；差距很小则加到 8 首甚至更多。将歌名/歌词提示泄漏给 ASR 或搜歌器会导致评测无效。老代码自带的“污染/循环”警告不是正确答案，歌词残留能搜到仍应计分。
