# 购电组合保函替换与追偿

交易台按企业组合办理履约保障，银行及现金记账方分别出具凭据。演练仅使用境内人民币、分为单位。

业务记录使用 [《担保交存与索赔交换》](docs/exchange.md) 的格式。`data/` 中含各参与方合成单据，可由 Python 3.11.2 读取，无需第三方包。SQLite 来自 Python 自带模块。

## 交换资料

在项目根目录启动本地资料源，可按 JSON 文件名访问记录。

```sh
python3 -m http.server --bind 127.0.0.1 --directory data 8411
```

外方回执联调另由以下进程提供。请求和回执结构见交换约定。
```sh
python3 peer.py --port 8412
```

## 资料校验

```sh
python3 -m unittest discover -s tests -v
```
