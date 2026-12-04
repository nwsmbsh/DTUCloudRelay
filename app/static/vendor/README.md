# 第三方前端资源（本地副本）

这里的文件是 **Bootstrap 5.3.3 的官方发行版原样副本**，不是修改过的代码。

| 文件 | 来源 | 大小 |
| --- | --- | --- |
| `bootstrap.min.css` | `https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css` | 232,800 B |
| `bootstrap.bundle.min.js` | `https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js` | 80,721 B |

License: MIT（版权声明保留在文件头部的 `/*! ... */` 注释里）。

## 为什么要放本地，不用 CDN

**因为 CDN 拉不到时，这个管理后台完全不可用。**

这不是假设 —— 已经实际发生过：页面把 Bootstrap 挂在 `cdn.jsdelivr.net` 上，在拿不到
公网的环境里（工业内网、很多云服务器、有防火墙的办公网）表现出来是：

- CSS 加载失败 → 整个页面没有任何样式，退化成一条竖排的裸 HTML
- `bootstrap.bundle.min.js` 加载失败 → **标签页切换是它提供的**，于是四个页面全部堆在一屏

这个工具的目标场景恰恰就是内网和云服务器，所以「依赖公网 CDN」这个设计从一开始就是错的。
`tools/selftest.py` 里有一条断言禁止 `index.html` 再出现任何外部 `http(s)://` 引用。

## 升级方式

Bootstrap 是一个静态依赖，没有安装步骤，升级就是替换这两个文件。重新获取时注意
**必须按字节保存**：直接看浏览器源码复制粘贴会破坏内容（min 文件里的 `>` 会被转义成
`&gt;`，`&&` 会变成 `&amp;`）。替换后用 `node --check bootstrap.bundle.min.js` 验证 JS
语法，并确认 CSS 的 `{` `}` 数量相等。

日志页的筛选下拉用的是**大写**级别名（`DEBUG`/`INFO`/...），与数据库里存的日志级别一致；
而配置页的「日志级别」下拉用的是**小写**（`debug`/`info`/...），与 `_enum` 类型的存储
约定一致。这两处大小写不同是**故意的**，改之前先看 [`docs/DESIGN.md` §8.1](../../../docs/DESIGN.md#81-实现约束改动前务必先读)。
