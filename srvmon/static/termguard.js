'use strict';
/* What the other side may ask of the terminal. xterm.js 6.0.0 takes repeat counts up to 2^31-1 and works through them one by
   one, so a few bytes from a hostile server could hang the tab. A sequence that asks for more than a screenful is left out. */
const GUARDED = [{ final: 'b' }, { final: 'I' }, { final: 'Z' }, { final: 'L' }, { final: 'M' }, { final: 'S' }, { final: 'T' }, { final: '@' }, { final: 'P' }, { final: 'X' },
  { intermediates: ' ', final: '@' }, { intermediates: ' ', final: 'A' }, { intermediates: "'", final: '}' }, { intermediates: "'", final: '~' }];
const COLOUR_CODES = [4, 10, 11, 12, 104];      // lists of colours, worked through entry by entry
const COLOUR_LENGTH = 8192;                     // all 256 colours in one sequence need about 6 KB
const STEPS = 2e6;                              // for one piece of output (64 KB at most): many allowed counts add up, too

const countOf = (params) => { const n = Array.isArray(params) ? params[0] : 0; return (Array.isArray(n) ? n[0] : n) || 1; };
const screenful = (cols, rows) => Math.max(2000, cols * rows);
/* parser: term.parser; size(): [cols, rows]; before(): length of the text in the cell before the cursor, which "b" repeats.
   Returns a function to call when a piece of output has been worked through. */
function guardParser(parser, size, before) {
  let left = STEPS;
  for (const id of GUARDED) parser.registerCsiHandler(id, (params) => {
    const count = countOf(params), steps = id.final === 'b' ? count * Math.max(1, before()) : count;
    if (!(steps <= screenful(...size())) || steps > left) return true;         // true: done with it, nothing happens
    left -= steps;
    return false;                                                             // false: on to xterm's own handler
  });
  for (const code of COLOUR_CODES) parser.registerOscHandler(code, (data) => data.length > COLOUR_LENGTH);
  return () => { left = STEPS; };
}
if (typeof module !== 'undefined') module.exports = { GUARDED, COLOUR_CODES, COLOUR_LENGTH, STEPS, countOf, screenful, guardParser };
