# 已授权前端资源采集工具

基于 Python 的前端资源采集工具，用于在已授权的前提下，采集前端页面的静态资源、网络请求、源码映射、WebGL 资源等信息。

## ⚠️ 使用声明

本工具仅用于**合法授权**的场景。使用者必须拥有目标资源的合法访问权限，严禁用于任何未经授权的数据采集。

## 功能特性

- 采集页面静态资源（JS、CSS、图片、字体等）
- 捕获网络请求与响应
- 提取源码映射（Source Map）
- 识别游戏引擎类型（Unity、Unreal、Cocos 等）
- WebGL 资源提取

## 环境要求

- Python 3.9+
- Playwright 浏览器驱动

## 安装

```bash
# 克隆仓库
git clone https://github.com/origamihe/FrontendCollector
cd gameOrigin

# 创建虚拟环境
python -m venv .venv
.venv\Scripts\activate   # Windows

# 安装依赖
pip install -r requirements.txt

# 安装 Playwright 浏览器
playwright install chromium
```

## 配置

复制 `.env.example` 为 `.env`，填写认证信息：

```env
COOKIE=你的Cookie
TOKEN=你的Token
AUTH_HEADER=自定义认证头
```

## 使用

```bash
python main.py
```

## 免责声明

本工具仅供学习和合法授权场景使用，使用者需自行承担所有法律责任。