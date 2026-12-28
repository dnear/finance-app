/* Scan struk belanja: OCR berjalan di HP/browser (Tesseract.js), foto tidak
   dikirim ke server. Hasil bacaan hanya mengisi form, pengguna tetap cek
   sebelum simpan. */
(function () {
    'use strict';

    function parseAmountToken(token) {
        var cleaned = String(token).replace(/[^\d.,]/g, '');
        if (!cleaned) return null;
        // Format Indonesia: 1.500.000 atau 1.500.000,00 ; juga 1500000
        if (/^\d{1,3}(\.\d{3})+(,\d{1,2})?$/.test(cleaned)) {
            return parseFloat(cleaned.replace(/\./g, '').replace(',', '.'));
        }
        if (/^\d+(,\d{1,2})?$/.test(cleaned)) {
            return parseFloat(cleaned.replace(',', '.'));
        }
        if (/^\d+\.\d{1,2}$/.test(cleaned)) {
            return parseFloat(cleaned);
        }
        var digits = cleaned.replace(/\D/g, '');
        return digits ? parseFloat(digits) : null;
    }

    function amountsInLine(line) {
        var matches = line.match(/\d[\d.,]*\d|\d/g) || [];
        var out = [];
        matches.forEach(function (m) {
            var value = parseAmountToken(m);
            if (value !== null && value >= 100) out.push(value);
        });
        return out;
    }

    var TOTAL_KEYWORDS = [
        'grand total', 'total bayar', 'total belanja', 'total harga',
        'total tagihan', 'jumlah bayar', 'total pembayaran', 'total',
        'bayar', 'amount due', 'total due'
    ];
    var SKIP_KEYWORDS = [
        'subtotal', 'sub total', 'kembalian', 'change', 'tunai', 'cash',
        'kembali', 'diskon', 'discount', 'ppn', 'pajak', 'tax', 'poin',
        'point', 'hemat', 'saving'
    ];

    function findTotal(lines) {
        var best = null;
        lines.forEach(function (line, idx) {
            var lower = line.toLowerCase();
            if (SKIP_KEYWORDS.some(function (k) { return lower.indexOf(k) !== -1; })) return;
            var rank = -1;
            var trimmed = lower.replace(/^[^a-z]+/, '');
            TOTAL_KEYWORDS.forEach(function (k, i) {
                if (trimmed.indexOf(k) === 0 && rank === -1) rank = TOTAL_KEYWORDS.length - i;
            });
            if (rank === -1) return;
            var amounts = amountsInLine(line);
            // Angka total kadang di baris berikutnya.
            if (!amounts.length && lines[idx + 1]) amounts = amountsInLine(lines[idx + 1]);
            if (!amounts.length) return;
            var value = Math.max.apply(null, amounts);
            if (!best || rank > best.rank || (rank === best.rank && idx > best.idx)) {
                best = { value: value, rank: rank, idx: idx };
            }
        });
        return best ? best.value : null;
    }

    function findDate(text) {
        var m = text.match(/(\d{4})-(\d{1,2})-(\d{1,2})/);
        if (m) return buildDate(+m[1], +m[2], +m[3]);
        m = text.match(/(\d{1,2})[\/\-.](\d{1,2})[\/\-.](\d{2,4})/);
        if (m) {
            var year = +m[3];
            if (year < 100) year += 2000;
            return buildDate(year, +m[2], +m[1]);
        }
        return null;
    }

    function buildDate(year, month, day) {
        if (month < 1 || month > 12 || day < 1 || day > 31 || year < 2000 || year > 2100) return null;
        var pad = function (n) { return (n < 10 ? '0' : '') + n; };
        return year + '-' + pad(month) + '-' + pad(day);
    }

    function findMerchant(lines) {
        for (var i = 0; i < Math.min(lines.length, 6); i++) {
            var line = lines[i].trim();
            if (line.length < 3 || line.length > 60) continue;
            if (!/[A-Za-z]{3,}/.test(line)) continue;
            if (/^(jl\.|jalan|telp|telepon|npwp|kasir|no\.|struk|receipt)/i.test(line)) continue;
            return line.replace(/\s+/g, ' ');
        }
        return null;
    }

    function parseReceiptText(text) {
        var lines = String(text || '').split(/\r?\n/).map(function (l) { return l.trim(); })
            .filter(function (l) { return l.length > 0; });
        return {
            total: findTotal(lines),
            date: findDate(text || ''),
            merchant: findMerchant(lines),
            lines: lines
        };
    }

    // Diekspos untuk pengujian parser.
    window.parseReceiptText = parseReceiptText;

    var btn = document.getElementById('scan-receipt-btn');
    var input = document.getElementById('scan-receipt-input');
    var status = document.getElementById('scan-receipt-status');
    if (!btn || !input) return;

    function setStatus(message, isError) {
        if (!status) return;
        status.textContent = message || '';
        status.className = 'small mt-2 ' + (isError ? 'text-danger' : 'text-muted');
    }

    function loadTesseract() {
        if (window.Tesseract) return Promise.resolve(window.Tesseract);
        return new Promise(function (resolve, reject) {
            var script = document.createElement('script');
            script.src = 'https://cdn.jsdelivr.net/npm/tesseract.js@5/dist/tesseract.min.js';
            script.onload = function () { resolve(window.Tesseract); };
            script.onerror = function () { reject(new Error('load')); };
            document.head.appendChild(script);
        });
    }

    function fillForm(result) {
        var filled = [];
        var typeSel = document.getElementById('type');
        if (typeSel && typeSel.value !== 'expense') {
            typeSel.value = 'expense';
            typeSel.dispatchEvent(new Event('change', { bubbles: true }));
        }
        if (result.total) {
            var amountDisplay = document.getElementById('amount_display');
            if (amountDisplay) {
                amountDisplay.value = String(Math.round(result.total));
                amountDisplay.dispatchEvent(new Event('input', { bubbles: true }));
                filled.push('jumlah');
            }
        }
        if (result.merchant) {
            var desc = document.getElementById('description');
            if (desc && !desc.value) { desc.value = result.merchant; filled.push('deskripsi'); }
        }
        if (result.date) {
            var dateInput = document.getElementById('date');
            if (dateInput) {
                var timePart = (dateInput.value || '').split('T')[1] || '12:00';
                dateInput.value = result.date + 'T' + timePart;
                filled.push('tanggal');
            }
        }
        return filled;
    }

    btn.addEventListener('click', function () { input.click(); });

    input.addEventListener('change', function () {
        var file = input.files && input.files[0];
        input.value = '';
        if (!file) return;
        btn.disabled = true;
        setStatus(btn.getAttribute('data-loading-text') || 'Membaca struk...');
        loadTesseract().then(function (Tesseract) {
            return Tesseract.recognize(file, 'ind', {
                langPath: 'https://tessdata.projectnaptha.com/4.0.0',
                logger: function (m) {
                    if (m.status === 'recognizing text') {
                        setStatus((btn.getAttribute('data-loading-text') || 'Membaca struk...') +
                            ' ' + Math.round(m.progress * 100) + '%');
                    }
                }
            });
        }).then(function (res) {
            var result = parseReceiptText(res.data.text);
            var filled = fillForm(result);
            if (filled.length) {
                setStatus((btn.getAttribute('data-done-text') || 'Terisi:') + ' ' + filled.join(', ') +
                    '. ' + (btn.getAttribute('data-check-text') || 'Cek dulu sebelum simpan.'));
            } else {
                setStatus(btn.getAttribute('data-fail-text') ||
                    'Total tidak terbaca, isi manual saja.', true);
            }
        }).catch(function () {
            setStatus(btn.getAttribute('data-fail-text') ||
                'Gagal membaca struk, isi manual saja.', true);
        }).then(function () { btn.disabled = false; });
    });
})();
