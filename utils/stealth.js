(() => {
    // ============================================================
    // 1. Navigator.prototype.webdriver — 原型链修补
    // ============================================================
    try {
        var navProto = Object.getPrototypeOf(navigator);
        if ('webdriver' in navProto) {
            delete navProto.webdriver;
        }
        // L2 修复：真实非自动化 Chrome 中 navigator.webdriver 为布尔 false，
        // 而非 undefined。检测脚本常用 `navigator.webdriver !== false` 判定自动化。
        Object.defineProperty(navProto, 'webdriver', {
            get: function () { return false; },
            configurable: true,
            enumerable: true
        });
    } catch (_) { }

    // ============================================================
    // 2. 动态清理 CDP 泄露变量
    // ============================================================
    try {
        var _keys = Object.getOwnPropertyNames(window);
        for (var i = 0; i < _keys.length; i++) {
            if (_keys[i].indexOf('cdc_') === 0 || _keys[i].indexOf('__cdc_') === 0) {
                delete window[_keys[i]];
            }
        }
    } catch (_) { }

    // ============================================================
    // 3. navigator.plugins — 真实的 PluginArray
    // ============================================================
    try {
        function _FakePlugin(name, filename, desc) {
            this.name = name;
            this.filename = filename;
            this.description = desc;
            // L1 修复：真实 PDF 插件关联至少 1 个 MIME 类型
            this.length = 2;
            Object.setPrototypeOf(this, Plugin.prototype);
            // M8 修复：Plugin.item(index) 必须返回该索引对应的 MimeType 对象，
            // 其 enabledPlugin 回指当前插件；越界才返回 null。
            // 这样 navigator.plugins[0].item(0).enabledPlugin === navigator.plugins[0]
            // 的交叉校验与真实 Chrome 一致。
            var _mimeDefs = [
                { type: 'application/pdf', description: 'Portable Document Format', suffixes: 'pdf' },
                { type: 'text/pdf', description: 'Portable Document Format', suffixes: 'pdf' }
            ];
            this.item = function (index) {
                var idx = Number(index);
                if (!isFinite(idx) || Math.floor(idx) !== idx || idx < 0 || idx >= this.length) {
                    return null;
                }
                var def = _mimeDefs[idx];
                if (!def) return null;
                var mime = {
                    type: def.type,
                    description: def.description,
                    suffixes: def.suffixes,
                    enabledPlugin: this
                };
                try { Object.setPrototypeOf(mime, MimeType.prototype); } catch (_) { }
                return mime;
            };
            this.namedItem = function (type) {
                for (var m = 0; m < this.length; m++) {
                    var mimeItem = this.item(m);
                    if (mimeItem && mimeItem.type === type) return mimeItem;
                }
                return null;
            };
        }
        function _FakePluginArray() {
            var plugins = [
                new _FakePlugin('PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                new _FakePlugin('Chrome PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                new _FakePlugin('Chromium PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                new _FakePlugin('Microsoft Edge PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                new _FakePlugin('WebKit built-in PDF', 'internal-pdf-viewer', 'Portable Document Format'),
            ];
            for (var j = 0; j < plugins.length; j++) { this[j] = plugins[j]; }
            this.length = plugins.length;
            this.item = function (i) { return this[i] || null; };
            this.namedItem = function (n) { for (var k = 0; k < this.length; k++) { if (this[k].name === n) return this[k]; } return null; };
            this.refresh = function () { };
            Object.setPrototypeOf(this, PluginArray.prototype);
        }
        // M7 修复：真实浏览器中 navigator.plugins 是单例，
        // `navigator.plugins === navigator.plugins` 必须为 true。缓存实例。
        var _plugins_singleton = null;
        Object.defineProperty(navigator, 'plugins', {
            get: function () {
                if (!_plugins_singleton) _plugins_singleton = new _FakePluginArray();
                return _plugins_singleton;
            },
            configurable: true,
            enumerable: true
        });
    } catch (_) { }

    // ============================================================
    // 4. navigator.mimeTypes — 真实的 MimeTypeArray
    // ============================================================
    try {
        function _FakeMimeType(type, desc, suffixes) {
            this.type = type;
            this.description = desc;
            this.suffixes = suffixes;
            // L1 修复：MIME 类型的 enabledPlugin 应指向真实 PDF 插件对象，
            // 而非 null（与 plugins[].length 交叉校验）
            this.enabledPlugin = (navigator.plugins && navigator.plugins[0]) || null;
            Object.setPrototypeOf(this, MimeType.prototype);
        }
        function _FakeMimeTypeArray() {
            var types = [
                new _FakeMimeType('application/pdf', 'Portable Document Format', 'pdf'),
                new _FakeMimeType('text/pdf', 'Portable Document Format', 'pdf'),
            ];
            for (var j = 0; j < types.length; j++) { this[j] = types[j]; }
            this.length = types.length;
            this.item = function (i) { return this[i] || null; };
            this.namedItem = function (n) { for (var k = 0; k < this.length; k++) { if (this[k].type === n) return this[k]; } return null; };
            Object.setPrototypeOf(this, MimeTypeArray.prototype);
        }
        // M7 修复：mimeTypes 同样必须是单例
        var _mimeTypes_singleton = null;
        Object.defineProperty(navigator, 'mimeTypes', {
            get: function () {
                if (!_mimeTypes_singleton) _mimeTypes_singleton = new _FakeMimeTypeArray();
                return _mimeTypes_singleton;
            },
            configurable: true,
            enumerable: true
        });
    } catch (_) { }

    // ============================================================
    // 5. navigator.languages — 正常设置
    // ============================================================
    try {
        Object.defineProperty(navigator, 'languages', {
            get: function () { return ['zh-CN', 'zh', 'en']; },
            configurable: true
        });
    } catch (_) { }

    // ============================================================
    // 6. window.chrome — 补全缺失属性
    // ============================================================
    try {
        if (window.chrome) {
            if (!window.chrome.runtime) window.chrome.runtime = {};
            // L3 修复：每个方法用独立函数，避免 connect === sendMessage 被检测；
            // getURL / getManifest 返回符合真实契约的值而非 undefined。
            var _safeStubs = {
                connect: function () { return { onMessage: { addListener: function () { } }, postMessage: function () { }, disconnect: function () { } }; },
                sendMessage: function () { },
                getManifest: function () { return {}; },
                getURL: function (path) { return 'chrome-extension://invalid/' + (path || ''); },
                reload: function () { },
                restart: function () { }
            };
            var _safeMethods = ['connect', 'sendMessage', 'getManifest', 'getURL', 'reload', 'restart'];
            for (var j = 0; j < _safeMethods.length; j++) {
                if (typeof window.chrome.runtime[_safeMethods[j]] !== 'function') {
                    window.chrome.runtime[_safeMethods[j]] = _safeStubs[_safeMethods[j]];
                }
            }
            if (!window.chrome.webstore) window.chrome.webstore = {};
            if (!window.chrome.csi) window.chrome.csi = function () { };
            if (!window.chrome.loadTimes) window.chrome.loadTimes = function () { };
        }
    } catch (_) { }

    // ============================================================
    // 7. Permissions API — 关键权限返回 granted
    // ============================================================
    try {
        if (navigator.permissions && navigator.permissions.query) {
            var _origQuery = navigator.permissions.query.bind(navigator.permissions);
            navigator.permissions.query = function (desc) {
                var _grantedNames = ['notifications', 'clipboard-read', 'clipboard-write', 'geolocation'];
                // L3 修复：返回真实 PermissionStatus 形态的对象。
                // 优先用原始 query 成功结果克隆状态，失败时用原型链伪装实例，
                // 使 `instanceof PermissionStatus` 成立。
                function _fakeStatus(state) {
                    var status = { state: state, onchange: null };
                    if (typeof PermissionStatus !== 'undefined' && PermissionStatus.prototype) {
                        try { Object.setPrototypeOf(status, PermissionStatus.prototype); } catch (_) { }
                    }
                    return status;
                }
                if (desc && _grantedNames.indexOf(desc.name) !== -1) {
                    return Promise.resolve(_fakeStatus('granted'));
                }
                return _origQuery(desc)['catch'](function () { return _fakeStatus('prompt'); });
            };
        }
    } catch (_) { }

    // ============================================================
    // 8. WebGL 指纹伪装
    // ============================================================
    try {
        var _glGetParam = WebGLRenderingContext.prototype.getParameter;
        var _gl2GetParam = WebGL2RenderingContext.prototype.getParameter;
        var _patchGL = function (origFn) {
            return function (pname) {
                if (pname === 37445) return 'Intel Inc.';
                if (pname === 37446) return 'Intel Iris OpenGL Engine';
                return origFn.call(this, pname);
            };
        };
        if (_glGetParam) WebGLRenderingContext.prototype.getParameter = _patchGL(_glGetParam);
        if (_gl2GetParam) WebGL2RenderingContext.prototype.getParameter = _patchGL(_gl2GetParam);
    } catch (_) { }

    // ============================================================
    // 9. Screen 尺寸规格化
    // ============================================================
    try {
        if (screen.width <= 0 || screen.height <= 0) {
            Object.defineProperties(screen, {
                width: { get: function () { return 1920; }, configurable: true },
                height: { get: function () { return 1080; }, configurable: true },
                availWidth: { get: function () { return 1920; }, configurable: true },
                availHeight: { get: function () { return 1040; }, configurable: true },
                colorDepth: { get: function () { return 24; }, configurable: true },
                pixelDepth: { get: function () { return 24; }, configurable: true },
            });
        }
    } catch (_) { }

})();
