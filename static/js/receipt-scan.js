/* Scan struk belanja: AI vision lewat server (OpenRouter) sebagai jalur utama,
   OCR di HP/browser (Tesseract.js) sebagai fallback bila AI gagal/kuota habis.
   Hasil bacaan hanya mengisi form, pengguna tetap cek sebelum simpan. */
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
        var matches = line.match(/\d[\d.,]*(?:[.,] ?\d{3})+|\d[\d.,]*\d|\d/g) || [];
        matches = matches.map(function (m) { return m.replace(/ /g, ''); });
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

    var PAYMENT_KEYWORDS = ['non tunai', 'purchase', 'debit', 'qris', 'ewallet', 'e-wallet'];

    function findTotal(lines) {
        var candidates = [];
        lines.forEach(function (line, idx) {
            var lower = line.toLowerCase();
            var isNonTunai = lower.indexOf('non tunai') !== -1;
            if (!isNonTunai && SKIP_KEYWORDS.some(function (k) {
                return lower.indexOf(k) !== -1;
            })) return;
            var trimmed = lower.replace(/^[^a-z]+/, '');
            var rank = -1;
            TOTAL_KEYWORDS.forEach(function (k, i) {
                if (trimmed.indexOf(k) === 0 && rank === -1) rank = TOTAL_KEYWORDS.length - i;
            });
            if (rank === -1 && PAYMENT_KEYWORDS.some(function (k) {
                return lower.indexOf(k) !== -1;
            })) rank = 1;
            if (rank === -1) return;
            var amounts = amountsInLine(line);
            if (!amounts.length && lines[idx + 1]) amounts = amountsInLine(lines[idx + 1]);
            if (!amounts.length) return;
            candidates.push({ value: Math.max.apply(null, amounts), rank: rank, idx: idx });
        });
        if (!candidates.length) return null;
        var votes = {};
        candidates.forEach(function (c) {
            if (!votes[c.value]) votes[c.value] = { count: 0, rank: 0, idx: -1 };
            votes[c.value].count += 1;
            votes[c.value].rank = Math.max(votes[c.value].rank, c.rank);
            votes[c.value].idx = Math.max(votes[c.value].idx, c.idx);
        });
        var best = null;
        Object.keys(votes).forEach(function (value) {
            var v = votes[value];
            var score = v.count * 1000 + v.rank * 10 + v.idx;
            if (!best || score > best.score) best = { value: parseFloat(value), score: score };
        });
        return best.value;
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

    var KNOWN_MERCHANTS = ['Indomaret', 'Alfamart', 'Alfamidi', 'Superindo',
        'Hypermart', 'Transmart', 'Lottemart', 'Circle K', 'Lawson', 'FamilyMart'];

    function findMerchant(lines) {
        var joined = lines.join(' ').toLowerCase();
        for (var k = 0; k < KNOWN_MERCHANTS.length; k++) {
            if (joined.indexOf(KNOWN_MERCHANTS[k].toLowerCase()) !== -1) {
                return KNOWN_MERCHANTS[k];
            }
        }
        for (var i = 0; i < Math.min(lines.length, 6); i++) {
            var line = lines[i].trim();
            if (line.length < 3 || line.length > 60) continue;
            if (!/[A-Za-z]{3,}/.test(line)) continue;
            if (/^(jl\.|jalan|telp|telepon|npwp|kasir|no\.|struk|receipt)/i.test(line)) continue;
            if (/struk transaksi/i.test(line)) continue;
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
    var cameraBox = document.getElementById('scan-camera');
    var video = document.getElementById('scan-video');
    var cameraStatus = document.getElementById('scan-camera-status');
    var captureBtn = document.getElementById('scan-capture-btn');
    var galleryBtn = document.getElementById('scan-gallery-btn');
    var closeBtn = document.getElementById('scan-close-btn');
    if (!btn || !input) return;

    function text(key, fallback) { return btn.getAttribute(key) || fallback; }
    function setStatus(message, isError) {
        if (!status) return;
        status.textContent = message || '';
        status.className = 'small mt-2 ' + (isError ? 'text-danger' : 'text-muted');
    }
    function setCameraStatus(message) {
        if (cameraStatus) cameraStatus.textContent = message || '';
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

    // Satu worker dipakai ulang supaya frame berikutnya jauh lebih cepat.
    var workerPromise = null;
    function getWorker() {
        if (!workerPromise) {
            workerPromise = loadTesseract().then(function (Tesseract) {
                return Tesseract.createWorker('ind', 1, {
                    langPath: 'https://tessdata.projectnaptha.com/4.0.0'
                });
            });
        }
        return workerPromise;
    }

    function recognize(image) {
        return getWorker().then(function (worker) {
            return worker.recognize(image);
        }).then(function (res) { return parseReceiptText(res.data.text); });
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

    function reportResult(result) {
        var filled = fillForm(result);
        if (filled.length) {
            setStatus(text('data-done-text', 'Terisi dari struk:') + ' ' + filled.join(', ') +
                '. ' + text('data-check-text', 'Cek dulu sebelum simpan.'));
            if (navigator.vibrate) navigator.vibrate(80);
            return true;
        }
        setStatus(text('data-fail-text', 'Total tidak terbaca, isi manual saja.'), true);
        return false;
    }


    // --- AI vision lewat server; gagal/kuota habis -> fallback OCR lokal ---
    function csrfToken() {
        var el = document.querySelector('#addTransactionModal input[name="csrf_token"]');
        return el ? el.value : '';
    }

    function aiScan(dataUrl) {
        return fetch('/api/scan-receipt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
            body: JSON.stringify({ image: dataUrl })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data.ok || !data.total) throw new Error(data.error || 'ai');
            return data;
        });
    }

    function fillFromAI(data) {
        var desc = data.merchant || 'Belanja';
        if (data.items && data.items.length) {
            desc += ': ' + data.items.map(function (it) {
                return it.name + (it.price ? ' Rp' + Math.round(it.price).toLocaleString('id-ID') : '');
            }).join(', ');
        }
        var filled = fillForm({ total: data.total, merchant: null, date: data.date });
        var descEl = document.getElementById('description');
        if (descEl && !descEl.value) { descEl.value = desc.slice(0, 250); filled.push('deskripsi'); }
        if (data.category) {
            var catSel = document.getElementById('category_id');
            if (catSel) {
                for (var i = 0; i < catSel.options.length; i++) {
                    if (catSel.options[i].text.trim().toLowerCase() ===
                        String(data.category).toLowerCase()) {
                        catSel.value = catSel.options[i].value;
                        filled.push('kategori');
                        break;
                    }
                }
            }
        }
        if (filled.length) {
            setStatus('Terisi dari AI: ' + filled.join(', ') + '. Cek dulu sebelum simpan.');
            if (navigator.vibrate) navigator.vibrate(80);
            return true;
        }
        return false;
    }

    function canvasToDataUrl(canvas) {
        return canvas.toDataURL('image/jpeg', 0.85);
    }

    function fileToDataUrl(file) {
        return new Promise(function (resolve, reject) {
            var img = new Image();
            var url = URL.createObjectURL(file);
            img.onload = function () {
                URL.revokeObjectURL(url);
                var scale = Math.min(1, 1600 / Math.max(img.width, img.height));
                var canvas = document.createElement('canvas');
                canvas.width = Math.round(img.width * scale);
                canvas.height = Math.round(img.height * scale);
                canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
                resolve(canvasToDataUrl(canvas));
            };
            img.onerror = reject;
            img.src = url;
        });
    }

    // --- Kamera realtime ---
    var stream = null;
    var scanning = false;
    var lastTotal = null;
    var stableCount = 0;
    var scanTimer = null;

    function stopCamera() {
        scanning = false;
        if (scanTimer) { clearTimeout(scanTimer); scanTimer = null; }
        if (stream) {
            stream.getTracks().forEach(function (t) { t.stop(); });
            stream = null;
        }
        if (video) video.srcObject = null;
        if (cameraBox) cameraBox.classList.add('d-none');
    }

    function grabFrame(color, full) {
        var canvas = document.createElement('canvas');
        var vw = video.videoWidth, vh = video.videoHeight;
        if (!vw || !vh) return null;
        // Potong area kotak panduan (82% x 62% di tengah), lebar maks 1000px.
        var cw = full ? vw : vw * 0.82, ch = full ? vh : vh * 0.62;
        var scale = Math.min(1.6, 1400 / cw);
        canvas.width = Math.round(cw * scale);
        canvas.height = Math.round(ch * scale);
        var ctx = canvas.getContext('2d');
        if (!color) ctx.filter = 'grayscale(1) contrast(1.35) brightness(1.05)';
        ctx.drawImage(video, (vw - cw) / 2, (vh - ch) / 2, cw, ch,
                      0, 0, canvas.width, canvas.height);
        return canvas;
    }

    function scanLoop() {
        if (!scanning) return;
        var frame = grabFrame();
        if (!frame) { scanTimer = setTimeout(scanLoop, 600); return; }
        recognize(frame).then(function (result) {
            if (!scanning) return;
            if (result.total) {
                if (result.total === lastTotal) stableCount += 1;
                else { lastTotal = result.total; stableCount = 1; }
                setCameraStatus(text('data-found-text', 'Total ketemu:') + ' Rp' +
                    Math.round(result.total).toLocaleString('id-ID') + ' ...');
                // Dua frame berturut-turut totalnya sama = cukup yakin.
                if (stableCount >= 2) {
                    var colorFrame = grabFrame(true, true);
                    stopCamera();
                    setStatus('Membaca dengan AI...');
                    aiScan(canvasToDataUrl(colorFrame)).then(fillFromAI).catch(function () {
                        reportResult(result);
                    });
                    return;
                }
            } else {
                setCameraStatus(text('data-aim-text',
                    'Arahkan struk ke dalam kotak, tahan sebentar...'));
            }
            scanTimer = setTimeout(scanLoop, 350);
        }).catch(function () {
            if (scanning) scanTimer = setTimeout(scanLoop, 1200);
        });
    }

    function startCamera() {
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            setStatus(text('data-nocamera-text',
                'Kamera tidak bisa dibuka, pilih dari galeri saja.'), true);
            input.click();
            return;
        }
        btn.disabled = true;
        // Kotak kamera + tombol cadangan langsung tampil, tidak menunggu
        // mesin OCR dan izin kamera selesai.
        cameraBox.classList.remove('d-none');
        setStatus('');
        setCameraStatus(text('data-loading-text', 'Membaca struk...'));
        cameraBox.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        var cameraReady = navigator.mediaDevices.getUserMedia({
            video: { facingMode: 'environment', width: { ideal: 1920 } },
            audio: false
        }).then(function (s) {
            stream = s;
            video.srcObject = s;
        });
        Promise.all([getWorker(), cameraReady]).then(function () {
            setCameraStatus(text('data-aim-text',
                'Arahkan struk ke dalam kotak, tahan sebentar...'));
            lastTotal = null; stableCount = 0; scanning = true;
            scanLoop();
        }).catch(function () {
            setCameraStatus(text('data-nocamera-text',
                'Kamera tidak bisa dibuka, pilih dari galeri saja.'));
        }).then(function () { btn.disabled = false; });
    }

    btn.addEventListener('click', function () {
        setStatus('Membuka kamera...');
        try { startCamera(); } catch (e) {
            setStatus('Gagal membuka kamera: ' + e.message + '. Pilih dari galeri saja.', true);
            input.click();
        }
    });
    if (closeBtn) closeBtn.addEventListener('click', stopCamera);
    if (galleryBtn) galleryBtn.addEventListener('click', function () {
        stopCamera();
        input.click();
    });
    if (captureBtn) captureBtn.addEventListener('click', function () {
        var frame = grabFrame();
        var colorFrame = grabFrame(true, true);
        if (!frame) return;
        scanning = false;
        if (scanTimer) { clearTimeout(scanTimer); scanTimer = null; }
        setCameraStatus('Membaca dengan AI...');
        aiScan(canvasToDataUrl(colorFrame)).then(function (data) {
            stopCamera();
            fillFromAI(data);
        }).catch(function () {
            recognize(frame).then(function (result) {
                stopCamera();
                reportResult(result);
            }).catch(function () {
                stopCamera();
                setStatus(text('data-fail-text', 'Total tidak terbaca, isi manual saja.'), true);
            });
        });
    });

    var modal = document.getElementById('addTransactionModal');
    if (modal) modal.addEventListener('hidden.bs.modal', stopCamera);

    input.addEventListener('change', function () {
        var file = input.files && input.files[0];
        input.value = '';
        if (!file) return;
        btn.disabled = true;
        setStatus('Membaca dengan AI...');
        fileToDataUrl(file).then(aiScan).then(fillFromAI).catch(function () {
            setStatus(text('data-loading-text', 'Membaca struk...'));
            return recognize(file).then(reportResult);
        }).catch(function () {
            setStatus(text('data-fail-text', 'Total tidak terbaca, isi manual saja.'), true);
        }).then(function () { btn.disabled = false; });
    });
})();
