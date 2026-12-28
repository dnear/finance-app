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
    var overlay = document.getElementById('scan-overlay');
    var video = document.getElementById('scan-video');
    var frozen = document.getElementById('scan-frozen');
    var band = document.getElementById('scan-band');
    var cameraStatus = document.getElementById('scan-camera-status');
    var captureBtn = document.getElementById('scan-capture-btn');
    var galleryBtn = document.getElementById('scan-gallery-btn');
    var closeBtn = document.getElementById('scan-close-btn');
    var review = document.getElementById('scan-review');
    if (!btn || !input || !overlay) return;

    function text(key, fallback) { return btn.getAttribute(key) || fallback; }
    function setStatus(message, isError) {
        if (!status) return;
        status.textContent = message || '';
        status.className = 'small mt-2 ' + (isError ? 'text-danger' : 'text-muted');
    }
    function setCameraStatus(message) {
        if (cameraStatus) cameraStatus.textContent = message || '';
    }
    function formatRp(n) { return Math.round(n).toLocaleString('id-ID'); }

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

    // --- Tebak kategori dari nama toko / isi struk ---
    var CATEGORY_HINTS = [
        [/coffee|kopi|cafe|kafe|resto|warung|bakso|mie|ayam|burger|pizza|sushi|bakery|roti|makan/i, /makan/i],
        [/indomaret|alfamart|alfamidi|superindo|hypermart|transmart|lottemart|lawson|circle k|familymart|supermarket|minimarket/i, /belanja/i],
        [/spbu|pertamina|shell|bensin|parkir|tol|grab|gojek|ojek/i, /transport/i],
        [/apotek|farmasi|klinik|rumah sakit/i, /kesehatan|obat/i]
    ];
    function guessCategoryId(result) {
        var haystack = ((result.merchant || '') + ' ' + (result.lines || []).join(' '));
        var select = document.getElementById('category_id');
        if (!select) return null;
        for (var i = 0; i < CATEGORY_HINTS.length; i++) {
            if (!CATEGORY_HINTS[i][0].test(haystack)) continue;
            for (var j = 0; j < select.options.length; j++) {
                var opt = select.options[j];
                if (opt.getAttribute('data-type') === 'expense' &&
                    CATEGORY_HINTS[i][1].test(opt.textContent)) return opt.value;
            }
        }
        return null;
    }

    // --- Layar review ---
    var reviewState = { categoryId: null, walletId: null, result: null };

    function buildPills(containerId, selectId, selectedId, onPick) {
        var container = document.getElementById(containerId);
        var select = document.getElementById(selectId);
        container.innerHTML = '';
        Array.prototype.forEach.call(select.options, function (opt) {
            if (!opt.value) return;
            if (selectId === 'category_id' && opt.getAttribute('data-type') !== 'expense') return;
            var pill = document.createElement('button');
            pill.type = 'button';
            pill.className = 'scan-pill' + (opt.value === selectedId ? ' active' : '');
            pill.textContent = selectId === 'wallet_id'
                ? opt.textContent.replace(/\s*\(Rp.*\)$/, '') : opt.textContent;
            pill.addEventListener('click', function () {
                onPick(opt.value);
                Array.prototype.forEach.call(container.children, function (c) {
                    c.classList.remove('active');
                });
                pill.classList.add('active');
            });
            container.appendChild(pill);
        });
    }

    function showReview(result) {
        reviewState.result = result;
        var amountInput = document.getElementById('scan-review-amount');
        amountInput.value = result.total ? formatRp(result.total) : '';
        document.getElementById('scan-review-merchant').value = result.merchant || '';
        document.getElementById('scan-review-date').value = result.date ||
            new Date().toISOString().slice(0, 10);
        var categorySelect = document.getElementById('category_id');
        var walletSelect = document.getElementById('wallet_id');
        reviewState.categoryId = guessCategoryId(result) ||
            (categorySelect.value && categorySelect.selectedOptions[0] &&
             categorySelect.selectedOptions[0].getAttribute('data-type') === 'expense'
                ? categorySelect.value : null);
        reviewState.walletId = walletSelect.value || null;
        buildPills('scan-review-categories', 'category_id', reviewState.categoryId,
            function (id) { reviewState.categoryId = id; });
        buildPills('scan-review-wallets', 'wallet_id', reviewState.walletId,
            function (id) { reviewState.walletId = id; });
        review.classList.remove('d-none');
        if (navigator.vibrate) navigator.vibrate(80);
    }

    function closeOverlay() {
        stopCamera();
        overlay.classList.add('d-none');
        review.classList.add('d-none');
        frozen.classList.add('d-none');
        band.classList.add('d-none');
        document.body.style.overflow = '';
    }

    document.getElementById('scan-review-back').addEventListener('click', closeOverlay);

    document.getElementById('scan-save-btn').addEventListener('click', function () {
        var amountRaw = document.getElementById('scan-review-amount').value.replace(/\D/g, '');
        if (!amountRaw || !reviewState.categoryId || !reviewState.walletId) {
            setCameraStatus('');
            alert(text('data-fail-text', 'Total tidak terbaca, isi manual saja.'));
            return;
        }
        var typeSel = document.getElementById('type');
        typeSel.value = 'expense';
        typeSel.dispatchEvent(new Event('change', { bubbles: true }));
        var amountDisplay = document.getElementById('amount_display');
        amountDisplay.value = amountRaw;
        amountDisplay.dispatchEvent(new Event('input', { bubbles: true }));
        document.getElementById('description').value =
            document.getElementById('scan-review-merchant').value;
        document.getElementById('category_id').value = reviewState.categoryId;
        document.getElementById('wallet_id').value = reviewState.walletId;
        var dateValue = document.getElementById('scan-review-date').value;
        if (dateValue) {
            var dateInput = document.getElementById('date');
            var timePart = (dateInput.value || '').split('T')[1] || '12:00';
            dateInput.value = dateValue + 'T' + timePart;
        }
        try { sessionStorage.setItem('finance-scan-saved', '1'); } catch (e) {}
        closeOverlay();
        var form = amountDisplay.closest('form');
        if (form.requestSubmit) form.requestSubmit(); else form.submit();
    });

    // --- Kamera fullscreen ---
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
    }

    function grabFrame() {
        var canvas = document.createElement('canvas');
        var vw = video.videoWidth, vh = video.videoHeight;
        if (!vw || !vh) return null;
        var cw = vw * 0.86, ch = vh * 0.66;
        var scale = Math.min(1.6, 1400 / cw);
        canvas.width = Math.round(cw * scale);
        canvas.height = Math.round(ch * scale);
        var ctx = canvas.getContext('2d');
        ctx.filter = 'grayscale(1) contrast(1.35) brightness(1.05)';
        ctx.drawImage(video, (vw - cw) / 2, vh * 0.13, cw, ch,
                      0, 0, canvas.width, canvas.height);
        return canvas;
    }

    function processImage(image, frozenUrl) {
        scanning = false;
        if (scanTimer) { clearTimeout(scanTimer); scanTimer = null; }
        if (frozenUrl) {
            frozen.src = frozenUrl;
            frozen.classList.remove('d-none');
        }
        band.classList.remove('d-none');
        setCameraStatus(text('data-loading-text', 'Membaca struk...'));
        return recognize(image).then(function (result) {
            band.classList.add('d-none');
            frozen.classList.add('d-none');
            if (result.total) {
                stopCamera();
                showReview(result);
            } else {
                setCameraStatus(text('data-fail-text',
                    'Total tidak terbaca, isi manual saja.'));
                if (stream) { scanning = true; scanLoop(); }
            }
        }).catch(function () {
            band.classList.add('d-none');
            frozen.classList.add('d-none');
            setCameraStatus(text('data-fail-text',
                'Total tidak terbaca, isi manual saja.'));
            if (stream) { scanning = true; scanLoop(); }
        });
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
                setCameraStatus(text('data-found-text', 'Total ketemu:') +
                    ' Rp' + formatRp(result.total) + ' ...');
                if (stableCount >= 2) {
                    processImage(frame, frame.toDataURL('image/jpeg', 0.85));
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
        overlay.classList.remove('d-none');
        review.classList.add('d-none');
        document.body.style.overflow = 'hidden';
        setStatus('');
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            setCameraStatus(text('data-nocamera-text',
                'Kamera tidak bisa dibuka, pilih dari galeri saja.'));
            return;
        }
        setCameraStatus(text('data-loading-text', 'Membaca struk...'));
        // Kamera dibuka sendiri, tidak menunggu mesin OCR. Kalau kamera
        // belakang gagal, coba kamera apa pun yang tersedia.
        navigator.mediaDevices.getUserMedia({
            video: { facingMode: { ideal: 'environment' }, width: { ideal: 1920 } },
            audio: false
        }).catch(function () {
            return navigator.mediaDevices.getUserMedia({ video: true, audio: false });
        }).then(function (s) {
            stream = s;
            video.srcObject = s;
            var playPromise = video.play();
            if (playPromise) playPromise.catch(function () {});
            setCameraStatus(text('data-aim-text',
                'Arahkan struk ke dalam kotak, tahan sebentar...'));
            lastTotal = null; stableCount = 0; scanning = true;
            scanLoop();
        }).catch(function (err) {
            setCameraStatus(text('data-nocamera-text',
                'Kamera tidak bisa dibuka, pilih dari galeri saja.') +
                (err && err.name ? ' (' + err.name + ')' : ''));
        });
        getWorker().catch(function () {});
    }

    btn.addEventListener('click', startCamera);
    closeBtn.addEventListener('click', closeOverlay);
    galleryBtn.addEventListener('click', function () { input.click(); });
    captureBtn.addEventListener('click', function () {
        var frame = grabFrame();
        if (frame) processImage(frame, frame.toDataURL('image/jpeg', 0.85));
    });

    var modal = document.getElementById('addTransactionModal');
    if (modal) modal.addEventListener('hidden.bs.modal', closeOverlay);

    input.addEventListener('change', function () {
        var file = input.files && input.files[0];
        input.value = '';
        if (!file) return;
        overlay.classList.remove('d-none');
        review.classList.add('d-none');
        document.body.style.overflow = 'hidden';
        processImage(file, URL.createObjectURL(file));
    });

    // --- Confetti setelah simpan dari scan ---
    try {
        if (sessionStorage.getItem('finance-scan-saved') === '1') {
            sessionStorage.removeItem('finance-scan-saved');
            launchConfetti();
        }
    } catch (e) {}

    function launchConfetti() {
        var canvas = document.getElementById('scan-confetti');
        if (!canvas) return;
        canvas.classList.remove('d-none');
        canvas.width = window.innerWidth;
        canvas.height = window.innerHeight;
        var ctx = canvas.getContext('2d');
        var colors = ['#14b8a6', '#2dd4bf', '#0b3b5c', '#f59e0b', '#ffffff'];
        var pieces = [];
        for (var i = 0; i < 140; i++) {
            pieces.push({
                x: Math.random() * canvas.width,
                y: -20 - Math.random() * canvas.height * 0.4,
                w: 6 + Math.random() * 6, h: 8 + Math.random() * 8,
                vy: 2.4 + Math.random() * 3, vx: -1.4 + Math.random() * 2.8,
                rot: Math.random() * Math.PI, vr: -0.12 + Math.random() * 0.24,
                color: colors[i % colors.length]
            });
        }
        var start = Date.now();
        (function tick() {
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            pieces.forEach(function (p) {
                p.x += p.vx; p.y += p.vy; p.rot += p.vr;
                ctx.save();
                ctx.translate(p.x, p.y);
                ctx.rotate(p.rot);
                ctx.fillStyle = p.color;
                ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h);
                ctx.restore();
            });
            if (Date.now() - start < 2600) requestAnimationFrame(tick);
            else canvas.classList.add('d-none');
        })();
    }
})();
