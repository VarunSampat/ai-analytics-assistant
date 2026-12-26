// The big libraries load when first needed, not with the page: ECharts
// (~1 MB) when a chart is first drawn, SheetJS (~0.9 MB) on the first Excel
// download. As script tags in the page head they held up the whole page, so
// the numbers now show first. Same cdnjs files and integrity hashes as the
// tags they replace (cdnjs is in the CSP's script-src).
//   AIALazy.load('echarts').then(() => draw())
(function () {
    'use strict';
    var LIBS = {
        echarts: {
            global: 'echarts',
            src: 'https://cdnjs.cloudflare.com/ajax/libs/echarts/5.6.0/echarts.min.js',
            integrity: 'sha512-XSmbX3mhrD2ix5fXPTRQb2FwK22sRMVQTpBP2ac8hX7Dh/605hA2QDegVWiAvZPiXIxOV0CbkmUjGionDpbCmw==',
        },
        xlsx: {
            global: 'XLSX',
            src: 'https://cdnjs.cloudflare.com/ajax/libs/xlsx/0.18.5/xlsx.full.min.js',
            integrity: 'sha512-r22gChDnGvBylk90+2e/ycr3RVrDi8DIOkIGNhJlKfuyQM4tIRAI062MaV8sfjQKYVGjOBaZBOA87z+IhZE9DA==',
        },
    };
    var pending = {};
    // One download per library, however many charts ask at once. A failed one
    // (offline) is forgotten, so the next chart tries again.
    function load(name) {
        var lib = LIBS[name];
        if (!lib) return Promise.reject(new Error('Unknown library: ' + name));
        if (window[lib.global]) return Promise.resolve(window[lib.global]);
        if (pending[name]) return pending[name];
        pending[name] = new Promise(function (resolve, reject) {
            var s = document.createElement('script');
            function fail() {
                delete pending[name];
                s.remove();
                reject(new Error((name === 'xlsx' ? 'The spreadsheet library' : 'Charts') + ' could not load (check the connection).'));
            }
            s.src = lib.src;
            s.integrity = lib.integrity;
            s.crossOrigin = 'anonymous';
            s.referrerPolicy = 'no-referrer';
            s.async = true;
            s.onload = function () { if (window[lib.global]) resolve(window[lib.global]); else fail(); };
            s.onerror = fail;
            document.head.appendChild(s);
        });
        return pending[name];
    }
    window.AIALazy = {
        load: load,
        loaded: function (name) { var lib = LIBS[name]; return !!(lib && window[lib.global]); },
    };
})();
