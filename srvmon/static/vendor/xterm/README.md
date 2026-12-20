# xterm.js (terminal in the browser), unmodified

| file | from the npm package | version | licence |
|---|---|---|---|
| `xterm.js`, `xterm.css`, `LICENSE` | `@xterm/xterm` (`lib/`, `css/`) | 6.0.0 | MIT |
| `addon-fit.js`, `LICENSE.addon-fit` | `@xterm/addon-fit` (`lib/`) | 0.11.0 | MIT |

Source: https://github.com/xtermjs/xterm.js · downloaded from registry.npmjs.org, whose published `dist.integrity` matched:

- xterm-6.0.0.tgz `sha512-TQwDdQGtwwDt+2cgKDLn0IRaSxYu1tSUjgKarSDkUM0ZNiSRXFpjxEsvc/Zgc5kq5omJ+V0a8/kIM2WD3sMOYg==`
- addon-fit-0.11.0.tgz `sha512-jYcgT6xtVYhnhgxh3QgYDnnNMYTcf8ElbxxFzX0IZo+vabQqSPAjC3c1wJrKB5E19VwQei89QCiZZP86DCPF7g==`

Check the files: `sha256sum -c SHA256SUMS`

Updating: take both packages of one release, compare `npm view PACKAGE dist.integrity`, replace the files, this table and SHA256SUMS,
then open `terminal.html` on the mock and look for Content-Security-Policy errors in the browser console. `terminal.js` gives xterm's style
elements and style attributes to the CSS object model, so that the page needs no `unsafe-inline`; see `strictStyles()` there.
