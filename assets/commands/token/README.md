# /token 统计图素材

- `frame.png` 是洛可可的粉色格纹底图，`Molili-frame.png` 是 Molili 的薰衣草紫方格纸底图，`ATRI-frame.png` 是亚托莉（复用至 `亚托莉`、`ATRI`、`ATRI_English`、`ATRI_heart`、`ATRI_simplify`、`ATRI_unstable`）的海盐蓝水手条纹底图，`Neuro-frame.png` 是 Neuro 的奶油杏＋薄荷直播间网格底图，`玛丽（偶像）-frame.png` 是玛丽（偶像）的礼拜堂古典尖拱花窗暗纹与舞台聚光底图，`猫娘ATRI-frame.png` 是猫娘ATRI（同时作为所有未单独定制人设的默认通用底图）的雾蓝女仆咖啡厅波点蕾丝底图，`小鸟游星野-frame.png` 是小鸟游星野（泳装）的夏日碧海层叠波浪底图，`言叶-frame.png` 是言叶的冬日树枝桠与飘雪霜蓝底图，`洛灵-frame.png` 是洛灵的奶茶粉褐发色同系贵族菱格暗纹底图，`千绘莉-frame.png` 是千绘莉的紫罗兰甜品淋面底图。可编辑 SVG 源文件分别为 [Molili-frame.svg](Molili-frame.svg)、[ATRI-frame.svg](ATRI-frame.svg)、[Neuro-frame.svg](Neuro-frame.svg)、[玛丽（偶像）-frame.svg](玛丽（偶像）-frame.svg)、[猫娘ATRI-frame.svg](猫娘ATRI-frame.svg)、[小鸟游星野-frame.svg](小鸟游星野-frame.svg)、[言叶-frame.svg](言叶-frame.svg)、[洛灵-frame.svg](洛灵-frame.svg) 和 [千绘莉-frame.svg](千绘莉-frame.svg)，修改后按 1920 × 1080 导出同名 PNG。运行时只读取 PNG。
- `洛可可.png`、`Molili.png`、`ATRI.png`、`Neuro.png`、`玛丽（偶像）.png`、`猫娘ATRI.png`、`小鸟游星野.png`、`言叶.png`、`洛灵.png` 和 `千绘莉.png` 是透明立绘原图。Pillow 在每次查询时合成立绘、文字、表格和环图。
- `Xiaolai-Regular.ttf` 是小赖字体（Xiaolai SC Regular），授权见 [OFL.txt](OFL.txt)。

## 添加人设

将立绘放入本目录，在 [主题表](../../../atribot/commands/bromidic/token_report/__init__.py) 中添加一项。键名与 `atribot/LLMchat/character_setting` 下的文件名一致，去掉 `.txt`。

- `portrait_box` 依次为立绘左上角 x、y 和显示宽高。衣服下沿对齐面板上沿 y = 548，双手露在面板前面。
- `frame` 指定底图。`palette` 为前三个模型各设一组颜色，依次对应缓存命中、未命中输入、输出。表格和环图共用颜色，「其它模型」固定为灰色。
- 若只需调整整张卡片的色相，可以设置 `hue_shift` 角度。立绘保留原色。

更换素材或更新主题表后重启对应实例以刷新缓存。尚未单独定制的人设会自动回退使用 `猫娘ATRI` 默认主题
