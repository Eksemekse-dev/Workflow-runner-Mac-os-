// Dodane w LocalActions: AES-128 w czystym JS. window.crypto.subtle nie działa na http://
// spoza localhost, a logowanie do Udostępniania ekranu macOS wymaga AES-ECB.
const xtime = (a) => ((a << 1) ^ (a & 0x80 ? 0x1b : 0)) & 0xff;
const SBOX = (() => {
    const box = new Uint8Array(256), exp = [], log = [];
    for (let i = 0, x = 1; i < 255; i++) { exp[i] = x; log[x] = i; x ^= xtime(x); }
    const rot = (v, n) => ((v << n) | (v >> (8 - n))) & 0xff;
    for (let i = 0; i < 256; i++) {
        const v = i ? exp[(255 - log[i]) % 255] : 0;
        box[i] = v ^ rot(v, 1) ^ rot(v, 2) ^ rot(v, 3) ^ rot(v, 4) ^ 0x63;
    }
    return box;
})();

export function aes128EncryptBlock(key, block) {
    const round = new Uint8Array(key), state = new Uint8Array(block);
    const addKey = () => { for (let i = 0; i < 16; i++) state[i] ^= round[i]; };
    let rcon = 1;
    addKey();
    for (let r = 1; r <= 10; r++) {
        for (let i = 0; i < 4; i++) round[i] ^= SBOX[round[12 + (i + 1) % 4]];
        round[0] ^= rcon;
        rcon = xtime(rcon);
        for (let i = 4; i < 16; i++) round[i] ^= round[i - 4];
        const old = state.slice();
        for (let i = 0; i < 16; i++) state[i] = SBOX[old[(i + 4 * (i % 4)) % 16]];  // SubBytes + ShiftRows
        if (r < 10) {
            for (let c = 0; c < 16; c += 4) {
                const [a, b, d, e] = state.subarray(c, c + 4);
                const all = a ^ b ^ d ^ e;
                state[c] ^= all ^ xtime(a ^ b);
                state[c + 1] ^= all ^ xtime(b ^ d);
                state[c + 2] ^= all ^ xtime(d ^ e);
                state[c + 3] ^= all ^ xtime(e ^ a);
            }
        }
        addKey();
    }
    return state;
}
