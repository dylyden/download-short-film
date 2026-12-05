// UI Console logger
function logToConsole(message, type = 'info') {
    const consoleEl = document.getElementById('log-console');
    if (!consoleEl) return;
    
    const now = new Date().toLocaleTimeString();
    const line = document.createElement('div');
    line.className = `log-line ${type}`;
    line.innerHTML = `<span class="log-time">[${now}]</span> ${message}`;
    consoleEl.appendChild(line);
    consoleEl.scrollTop = consoleEl.scrollHeight;
}

// Global Application State
let currentSubdomain = null;
let currentId = null;
let currentSlug = null;
let currentProvider = null;
let currentTitle = null;
let currentOriginalTitle = null;
let currentDescription = null;
let currentCover = null;
let activeDownloadsState = {};
let ws = null;

function getSubdomainRequestHeaders(subdomain = null) {
    const headers = { 'Content-Type': 'application/json' };
    if (!subdomain || subdomain === 'toonspace') {
        const tsSession = (localStorage.getItem('df_cookie_toonspace') || '').trim();
        const tsUA = (localStorage.getItem('df_ua_toonspace') || '').trim();
        if (tsSession && tsSession !== 'cf_clearance=') {
            headers['X-ToonSpace-Session'] = tsSession;
        }
        if (tsUA) {
            headers['X-ToonSpace-User-Agent'] = tsUA;
        }
    }
    return headers;
}

function getDownloadRequestHeaders(subdomain = null) {
    return getSubdomainRequestHeaders(subdomain || currentSubdomain);
}

async function syncSavedCookiesToBackend() {
    const selectSub = document.getElementById('cookie-subdomain');
    if (!selectSub) return;
    const subdomainsList = Array.from(selectSub.options).map(opt => opt.value);
    await Promise.all(subdomainsList.map(async (sub) => {
        const cookieVal = localStorage.getItem(`df_cookie_${sub}`);
        const uaVal = localStorage.getItem(`df_ua_${sub}`);
        if (cookieVal && cookieVal !== 'cf_clearance=') {
            try {
                await fetch('/api/cookies', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        subdomain: sub,
                        cookie: cookieVal,
                        user_agent: uaVal || null
                    })
                });
            } catch (e) {
                console.error(`Error syncing cookies for ${sub}:`, e);
            }
        }
    }));
}

// Document Ready
document.addEventListener('DOMContentLoaded', () => {
    logToConsole('Application initialized.', 'system');
    
    // Connect WebSocket
    connectWebSocket();
    
    // Search handler
    const btnSearch = document.getElementById('btn-search');
    const searchInput = document.getElementById('search-query');
    
    // Proxy Settings Logic
    const enableProxy = document.getElementById('enable-proxy');
    const proxyInputGroup = document.getElementById('proxy-input-group');
    const proxyUrlInput = document.getElementById('proxy-url');
    const btnSaveProxy = document.getElementById('btn-save-proxy');

    // Load saved proxy settings
    const savedProxyEnabled = localStorage.getItem('proxyEnabled') === 'true';
    const savedProxyUrl = localStorage.getItem('proxyUrl') || '';
    
    if (enableProxy) {
        enableProxy.checked = savedProxyEnabled;
        if (proxyInputGroup) {
            proxyInputGroup.style.display = savedProxyEnabled ? 'flex' : 'none';
        }
        enableProxy.addEventListener('change', () => {
            if (proxyInputGroup) {
                proxyInputGroup.style.display = enableProxy.checked ? 'flex' : 'none';
            }
            localStorage.setItem('proxyEnabled', enableProxy.checked);
        });
    }

    if (proxyUrlInput) {
        proxyUrlInput.value = savedProxyUrl;
    }

    if (btnSaveProxy) {
        btnSaveProxy.addEventListener('click', () => {
            if (proxyUrlInput) {
                localStorage.setItem('proxyUrl', proxyUrlInput.value);
                logToConsole('Proxy configuration saved to local storage.', 'system');
            }
        });
    }
    
    if (btnSearch) {
        btnSearch.addEventListener('click', performSearch);
    }
    if (searchInput) {
        searchInput.addEventListener('input', () => {
            searchInput.style.height = 'auto';
            searchInput.style.height = Math.min(Math.max(searchInput.scrollHeight, 44), 180) + 'px';
        });
        searchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                performSearch();
            }
        });
    }

    const btnBackToResults = document.getElementById('btn-back-to-results');
    if (btnBackToResults) {
        btnBackToResults.addEventListener('click', () => {
            const showPanel = document.getElementById('show-panel');
            const resPanel = document.getElementById('results-panel');
            if (showPanel) showPanel.classList.add('hidden');
            if (resPanel) resPanel.classList.remove('hidden');
        });
    }
    
    // Episode actions — allow selection of EVERY episode regardless of Free/Premium badge
    const btnSelectAll = document.getElementById('btn-select-all');
    if (btnSelectAll) {
        btnSelectAll.addEventListener('click', () => {
            document.querySelectorAll('.ep-checkbox').forEach(cb => {
                cb.checked = true;
            });
        });
    }
    
    const btnSelectNone = document.getElementById('btn-select-none');
    if (btnSelectNone) {
        btnSelectNone.addEventListener('click', () => {
            document.querySelectorAll('.ep-checkbox').forEach(cb => cb.checked = false);
        });
    }
    
    const btnDownloadSelected = document.getElementById('btn-download-selected');
    if (btnDownloadSelected) {
        btnDownloadSelected.addEventListener('click', startSelectedDownloads);
    }

    initEpisodeDragSelection();
    
    // Clear logs
    const btnClearLogs = document.getElementById('btn-clear-logs');
    if (btnClearLogs) {
        btnClearLogs.addEventListener('click', () => {
            const consoleEl = document.getElementById('log-console');
            if (consoleEl) {
                consoleEl.innerHTML = '<div class="log-line system">[System] Console logs cleared.</div>';
            }
        });
    }

    // Queue management buttons
    const btnRetryError = document.getElementById('btn-retry-error');
    if (btnRetryError) {
        btnRetryError.addEventListener('click', retryErrorDownloads);
    }

    const btnRemoveComplete = document.getElementById('btn-remove-complete');
    if (btnRemoveComplete) {
        btnRemoveComplete.addEventListener('click', removeCompleteDownloads);
    }
    
    const btnClearAll = document.getElementById('btn-clear-all');
    const clearAllModal = document.getElementById('clear-all-modal');
    const btnCancelClear = document.getElementById('btn-cancel-clear');
    const btnConfirmClear = document.getElementById('btn-confirm-clear');

    if (btnClearAll && clearAllModal) {
        btnClearAll.addEventListener('click', () => {
            clearAllModal.style.display = 'flex';
        });
    }
    if (btnCancelClear && clearAllModal) {
        btnCancelClear.addEventListener('click', () => {
            clearAllModal.style.display = 'none';
        });
    }
    if (btnConfirmClear && clearAllModal) {
        btnConfirmClear.addEventListener('click', () => {
            clearAllModal.style.display = 'none';
            clearAllDownloads();
        });
    }

    // Initialize cookies setup
    initCookiesSettings();
});

// Hold Left-Click Drag & Rubber-Band Marquee Selection across Episode Grid
function initEpisodeDragSelection() {
    const gridEl = document.getElementById('episode-grid');
    if (!gridEl || gridEl.dataset.dragBound === 'true') return;
    gridEl.dataset.dragBound = 'true';

    let isDragging = false;
    let dragMode = 'marquee'; // 'paint' | 'marquee'
    let dragTargetState = true;
    let startClientX = 0;
    let startClientY = 0;
    let preDragStates = new Map();
    let marqueeEl = null;
    let autoScrollRaf = null;
    let lastClientX = 0;
    let lastClientY = 0;

    const getCardCheckbox = (target) => {
        const el = target && target.nodeType === 1 ? target : (target ? target.parentElement : null);
        const card = el ? el.closest('.ep-checkbox-card') : null;
        return card ? card.querySelector('.ep-checkbox') : null;
    };

    const ensureMarquee = () => {
        if (!marqueeEl) {
            marqueeEl = document.createElement('div');
            marqueeEl.className = 'ep-marquee-box hidden';
            document.body.appendChild(marqueeEl);
        }
        return marqueeEl;
    };

    const updateMarqueeSelection = (clientX, clientY) => {
        const box = ensureMarquee();
        const left = Math.min(startClientX, clientX);
        const top = Math.min(startClientY, clientY);
        const width = Math.abs(clientX - startClientX);
        const height = Math.abs(clientY - startClientY);

        if (width > 4 || height > 4) {
            box.classList.remove('hidden');
            box.style.left = `${left}px`;
            box.style.top = `${top}px`;
            box.style.width = `${width}px`;
            box.style.height = `${height}px`;
        } else {
            box.classList.add('hidden');
        }

        const right = left + width;
        const bottom = top + height;

        gridEl.querySelectorAll('.ep-checkbox-card').forEach((card) => {
            const cb = card.querySelector('.ep-checkbox');
            if (!cb) return;
            const rect = card.getBoundingClientRect();
            const intersects = !(rect.right < left || rect.left > right || rect.bottom < top || rect.top > bottom);
            if (intersects) {
                cb.checked = dragTargetState;
            } else if (preDragStates.has(cb)) {
                cb.checked = preDragStates.get(cb);
            }
        });
    };

    const stopAutoScroll = () => {
        if (autoScrollRaf) {
            cancelAnimationFrame(autoScrollRaf);
            autoScrollRaf = null;
        }
    };

    const runAutoScroll = () => {
        if (!isDragging) {
            stopAutoScroll();
            return;
        }
        const gridRect = gridEl.getBoundingClientRect();
        const edgeZone = 36;
        let delta = 0;
        if (lastClientY < gridRect.top + edgeZone) {
            delta = -10;
        } else if (lastClientY > gridRect.bottom - edgeZone) {
            delta = 10;
        }
        if (delta !== 0) {
            const prevScroll = gridEl.scrollTop;
            gridEl.scrollTop += delta;
            const scrolled = gridEl.scrollTop - prevScroll;
            if (scrolled !== 0 && dragMode === 'marquee') {
                startClientY -= scrolled;
                updateMarqueeSelection(lastClientX, lastClientY);
            }
        }
        autoScrollRaf = requestAnimationFrame(runAutoScroll);
    };

    // Suppress native label->checkbox toggle so pointer logic has sole control
    gridEl.addEventListener('click', (e) => {
        if (e.target && e.target.closest && e.target.closest('.ep-checkbox-card')) {
            e.preventDefault();
        }
    });

    gridEl.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        // Ignore clicks on scrollbar track itself
        if (e.offsetX > gridEl.clientWidth && e.target === gridEl) return;

        e.preventDefault();
        isDragging = true;
        startClientX = e.clientX;
        startClientY = e.clientY;
        lastClientX = e.clientX;
        lastClientY = e.clientY;

        preDragStates.clear();
        gridEl.querySelectorAll('.ep-checkbox').forEach((c) => {
            preDragStates.set(c, c.checked);
        });

        const directCb = getCardCheckbox(e.target);
        dragMode = 'marquee';
        if (directCb) {
            dragTargetState = !directCb.checked;
            directCb.checked = dragTargetState;
        } else {
            dragTargetState = true;
        }

        stopAutoScroll();
        autoScrollRaf = requestAnimationFrame(runAutoScroll);
    });

    window.addEventListener('pointermove', (e) => {
        if (!isDragging) return;
        if ((e.buttons & 1) === 0) {
            finishDrag();
            return;
        }
        lastClientX = e.clientX;
        lastClientY = e.clientY;

        if (dragMode === 'marquee') {
            updateMarqueeSelection(e.clientX, e.clientY);
        } else {
            // Paint mode: toggle any card under the pointer, OR switch to marquee if dragging across rows/gaps
            const hitEl = document.elementFromPoint(e.clientX, e.clientY);
            const cb = getCardCheckbox(hitEl);
            if (cb && cb.checked !== dragTargetState) {
                cb.checked = dragTargetState;
            }
        }
    });

    const finishDrag = () => {
        if (!isDragging) return;
        isDragging = false;
        stopAutoScroll();
        if (marqueeEl) {
            marqueeEl.classList.add('hidden');
        }
        preDragStates.clear();
    };

    window.addEventListener('pointerup', finishDrag);
    window.addEventListener('pointercancel', finishDrag);
    window.addEventListener('blur', finishDrag);
}

// Show/Hide Loading Overlay
function showLoading(show, message = 'Processing...') {
    const overlay = document.getElementById('loading-overlay');
    const msgEl = document.getElementById('loading-message');
    if (!overlay) return;
    
    if (show) {
        if (msgEl) msgEl.innerText = message;
        overlay.classList.remove('hidden');
    } else {
        overlay.classList.add('hidden');
    }
}

// Search Logic
let lastSearchResults = [];

async function performSearch() {
    const queryInput = document.getElementById('search-query');
    if (!queryInput) return;
    const query = queryInput.value.trim();
    if (!query) {
        logToConsole('Search query is empty.', 'warning');
        return;
    }
    
    showLoading(true, 'Searching for drama(s)...');
    const displayQuery = query.length > 80 ? query.substring(0, 80) + '...' : query.replace(/\n/g, ' ');
    logToConsole(`Searching for: "${displayQuery}"`, 'info');
    
    try {
        const response = await fetch('/api/search', {
            method: 'POST',
            headers: getSubdomainRequestHeaders(),
            body: JSON.stringify({ query: query })
        });
        
        if (!response.ok) {
            const err = await response.json();
            throw new Error(err.detail || 'Search request failed.');
        }
        
        const data = await response.json();
        showLoading(false);
        
        if (data.results && data.results.length > 0) {
            logToConsole(`Found ${data.results.length} result(s).`, 'success');
            // Auto-select ONLY if single URL and 1 result
            if (data.source === 'url' && data.results.length === 1) {
                const result = data.results[0];
                logToConsole(`Auto-selecting show: "${result.title || 'Resolved Show'}" (${result.subdomain})`, 'info');
                loadShowDetails(result.subdomain, result.id, result.slug, result.provider);
            } else {
                renderSearchResults(data.results, data.source);
            }
        } else {
            logToConsole('No matching shows found. Try adjusting the query.', 'warning');
            const resPanel = document.getElementById('results-panel');
            const showPanel = document.getElementById('show-panel');
            if (resPanel) resPanel.classList.add('hidden');
            if (showPanel) showPanel.classList.add('hidden');
        }
    } catch (e) {
        showLoading(false);
        logToConsole(`Search error: ${e.message}`, 'error');
    }
}

// Render Search Results List
function renderSearchResults(results, source = 'search') {
    lastSearchResults = results || [];
    const listEl = document.getElementById('search-results-list');
    const panelEl = document.getElementById('results-panel');
    const showPanel = document.getElementById('show-panel');
    const panelTitle = document.getElementById('results-panel-title');
    const countBadge = document.getElementById('results-count-badge');
    
    if (!listEl || !panelEl) return;
    listEl.innerHTML = '';
    if (showPanel) showPanel.classList.add('hidden');
    panelEl.classList.remove('hidden');
    
    if (panelTitle) {
        panelTitle.innerHTML = source === 'multi_url' 
            ? `<i class="fa-solid fa-list-check"></i> MULTI-URL SEARCH RESULTS` 
            : `<i class="fa-solid fa-list"></i> SELECT MATCHING SHOW`;
    }
    if (countBadge) {
        countBadge.innerText = `${results.length} SHOW${results.length > 1 ? 'S' : ''}`;
        countBadge.style.display = 'inline-block';
    }
    
    results.forEach(result => {
        const card = document.createElement('div');
        card.className = 'result-card';
        const rawCover = result.cover_url || result.cover || '';
        const coverSrc = rawCover ? rawCover.split('|')[0].trim() : '';
        const safeTitle = result.title || 'Untitled Show';
        
        card.innerHTML = `
            <div class="result-card-inner">
                <div class="result-card-thumb-wrap" style="position:relative;width:44px;height:58px;flex-shrink:0;">
                    ${coverSrc ? `
                        <img class="result-card-thumb" src="${coverSrc}" referrerpolicy="no-referrer" onerror="if(!this.dataset.proxied && this.src){this.dataset.proxied='true';this.src='/api/proxy_image?url='+encodeURIComponent(this.src);}else{this.style.display='none';var p=this.parentElement.querySelector('.result-card-thumb-placeholder');if(p)p.style.display='flex';}" alt="Cover">
                        <div class="result-card-thumb-placeholder" style="display:none;position:absolute;top:0;left:0;width:100%;height:100%;"><i class="fa-solid fa-film"></i></div>
                    ` : `
                        <div class="result-card-thumb-placeholder"><i class="fa-solid fa-film"></i></div>
                    `}
                </div>
                <div class="result-info">
                    <span class="result-title" title="${safeTitle}">${safeTitle}</span>
                    <div class="result-meta">
                        <span class="badge">${result.subdomain}</span>
                        ${result.episodes_count ? `<span class="badge badge-episodes"><i class="fa-solid fa-video"></i> ${result.episodes_count} EPs</span>` : ''}
                        ${typeof result.free_episodes_count === 'number' && result.subdomain === 'toonspace' ? `<span class="badge badge-tier-free">${result.free_episodes_count} Free</span>` : ''}
                        ${typeof result.premium_episodes_count === 'number' && result.premium_episodes_count > 0 ? `<span class="badge badge-tier-premium">${result.premium_episodes_count} Premium</span>` : ''}
                        ${result.url ? `<span class="result-url-preview text-muted" title="${result.url}">${result.url}</span>` : ''}
                    </div>
                </div>
            </div>
            <div class="result-action">
                <button class="btn btn-primary btn-xs btn-download-show" type="button"><i class="fa-solid fa-download"></i> Download</button>
            </div>
        `;
        const dlBtn = card.querySelector('.btn-download-show');
        if (dlBtn) {
            dlBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                downloadAllFromCard(result, dlBtn);
            });
        }
        card.addEventListener('click', (e) => {
            if (e.target.closest('.btn-download-show')) return;
            loadShowDetails(result.subdomain, result.id, result.slug, result.provider);
        });
        listEl.appendChild(card);
    });
}

// Download All Episodes directly from a Result Card
async function downloadAllFromCard(result, btn) {
    if (btn.dataset.loading === 'true') return;
    btn.dataset.loading = 'true';
    btn.disabled = true;
    btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Parsing...`;
    
    logToConsole(`Fetching episode details for "${result.title}"...`, 'info');
    
    try {
        const parseRes = await fetch('/api/parse', {
            method: 'POST',
            headers: getSubdomainRequestHeaders(result.subdomain),
            body: JSON.stringify({
                subdomain: result.subdomain,
                id: result.id,
                slug: result.slug,
                provider: result.provider
            })
        });
        
        if (!parseRes.ok) {
            const err = await parseRes.json().catch(() => ({}));
            throw new Error(err.detail || 'Failed to parse show details.');
        }
        
        const data = await parseRes.json();
        
        let episodes = [];
        if (data.episodes && data.episodes.length > 0) {
            episodes = data.episodes
                .map(e => parseInt(e.ep))
                .filter(n => !isNaN(n))
                .sort((a, b) => a - b);
        } else if (result.episodes_count) {
            episodes = Array.from({ length: result.episodes_count }, (_, i) => i + 1);
        }
        
        if (episodes.length === 0) {
            throw new Error('No episodes found for this series.');
        }
        
        btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> Queuing (${episodes.length})...`;
        logToConsole(`Enqueuing ${episodes.length} episode(s) for "${data.title || result.title}"...`, 'info');
        
        const proxyEnabledEl = document.getElementById('enable-proxy');
        const proxyUrlEl = document.getElementById('proxy-url');
        let proxy = undefined;
        if (proxyEnabledEl && proxyEnabledEl.checked && proxyUrlEl && proxyUrlEl.value.trim() !== '') {
            proxy = proxyUrlEl.value.trim();
        }
        
        const payload = {
            subdomain: result.subdomain,
            id: result.id,
            slug: result.slug,
            provider: result.provider || data.provider,
            show_title: data.title || result.title,
            original_title: data.original_title || result.title,
            description: data.description || '',
            cover: data.cover || result.cover_url || '',
            episodes: episodes
        };
        if (proxy) {
            payload.proxy = proxy;
        }
        
        const dlRes = await fetch('/api/download', {
            method: 'POST',
            headers: getDownloadRequestHeaders(result.subdomain),
            body: JSON.stringify(payload)
        });
        
        if (!dlRes.ok) {
            const err = await dlRes.json().catch(() => ({}));
            throw new Error(err.detail || 'Download request failed.');
        }
        
        btn.className = 'btn btn-success btn-xs';
        btn.innerHTML = `<i class="fa-solid fa-check"></i> Queued (${episodes.length})`;
        logToConsole(`Successfully enqueued ${episodes.length} episode(s) for "${data.title || result.title}".`, 'success');
        
        const dlTab = document.querySelector('[data-tab="downloads"]');
        if (dlTab) {
            dlTab.style.transition = 'color 0.3s';
            dlTab.style.color = '#38bdf8';
            setTimeout(() => { dlTab.style.color = ''; }, 1500);
        }
    } catch (e) {
        logToConsole(`Download error for "${result.title}": ${e.message}`, 'error');
        btn.className = 'btn btn-primary btn-xs btn-download-show';
        btn.innerHTML = `<i class="fa-solid fa-rotate-right"></i> Retry`;
        btn.disabled = false;
        btn.dataset.loading = 'false';
    }
}

// Fetch and Render Show Detail & Episode List
async function loadShowDetails(subdomain, id, slug, provider) {
    showLoading(true, 'Parsing show details and episodes...');
    try {
        const response = await fetch('/api/parse', {
            method: 'POST',
            headers: getSubdomainRequestHeaders(subdomain),
            body: JSON.stringify({ subdomain: subdomain, id: id, slug: slug, provider: provider })
        });
        
        if (!response.ok) {
            const err = await response.json();
            const detailMsg = typeof err.detail === 'object' ? JSON.stringify(err.detail) : (err.detail || 'Failed to parse show details.');
            throw new Error(detailMsg);
        }
        
        const data = await response.json();
        showLoading(false);
        
        // Save current metadata
        currentSubdomain = subdomain;
        currentId = id;
        currentSlug = slug;
        currentProvider = data.provider || '';
        currentTitle = data.title;
        currentOriginalTitle = data.original_title || '';
        currentDescription = data.description || '';
        currentCover = data.cover || '';
        
        // Render Details
        const titleEl = document.getElementById('show-title');
        const badgeEl = document.getElementById('show-badge');
        const freeBadgeEl = document.getElementById('show-free-badge');
        const premBadgeEl = document.getElementById('show-premium-badge');
        const descEl = document.getElementById('show-description');
        const coverEl = document.getElementById('show-cover');

        if (titleEl) titleEl.innerText = data.title;
        if (badgeEl) badgeEl.innerText = subdomain;
        if (freeBadgeEl && premBadgeEl) {
            const hasTierInfo = Array.isArray(data.episodes) && data.episodes.some(e => e.access_tier || e.accessTier);
            if (hasTierInfo) {
                const freeCnt = data.episodes.filter(e => e.is_free === true || e.access_tier === 'free' || e.accessTier === 'Free').length;
                const premCnt = data.episodes.filter(e => e.is_premium === true || e.access_tier === 'premium' || e.accessTier === 'Premium').length;
                freeBadgeEl.innerText = `${freeCnt} FREE`;
                freeBadgeEl.classList.remove('hidden');
                if (premCnt > 0) {
                    premBadgeEl.innerText = `${premCnt} PREMIUM`;
                    premBadgeEl.classList.remove('hidden');
                } else {
                    premBadgeEl.classList.add('hidden');
                }
            } else {
                freeBadgeEl.classList.add('hidden');
                premBadgeEl.classList.add('hidden');
            }
        }
        if (descEl) descEl.innerText = data.description || 'No description available.';
        
        if (coverEl) {
            if (data.cover) {
                const covers = data.cover.split('|');
                const primaryCover = (covers.length > 1 ? covers[1] : covers[0]).trim();
                coverEl.src = primaryCover;
                coverEl.classList.remove('hidden');
                coverEl.onerror = function() {
                    if (!this.dataset.proxied && this.src) {
                        this.dataset.proxied = 'true';
                        this.src = '/api/proxy_image?url=' + encodeURIComponent(this.src);
                    }
                };
            } else {
                coverEl.classList.add('hidden');
            }
        }
        
        // Render Episode Grid
        const gridEl = document.getElementById('episode-grid');
        if (gridEl) {
            gridEl.innerHTML = '';
            if (data.episodes && data.episodes.length > 0) {
                data.episodes.forEach(ep => {
                    const epCard = document.createElement('div');
                    const tierRaw = (ep.access_tier || ep.accessTier || '').toString().toLowerCase();
                    const isPremium = ep.is_premium === true || tierRaw === 'premium';
                    const isFree = ep.is_free === true || tierRaw === 'free';
                    epCard.className = `ep-checkbox-card${isPremium ? ' ep-tier-premium-card' : ''}`;

                    let tierBadgeHtml = '';
                    if (isFree) {
                        tierBadgeHtml = `<span class="ep-tier-badge tier-free">Free</span>`;
                    } else if (isPremium) {
                        tierBadgeHtml = `<span class="ep-tier-badge tier-premium">Premium</span>`;
                    }

                    const tooltipParts = [];
                    if (ep.title) tooltipParts.push(ep.title);
                    if (typeof ep.duration === 'number' && ep.duration > 0) {
                        const mins = Math.floor(ep.duration / 60);
                        const secs = String(Math.round(ep.duration % 60)).padStart(2, '0');
                        tooltipParts.push(`Duration: ${mins}:${secs}`);
                    }
                    if (isPremium) tooltipParts.push(`Premium (${ep.coin_cost || 7} coins)`);
                    else if (isFree) tooltipParts.push('Free Episode');
                    if (ep.media_available === false) tooltipParts.push('Media URL unavailable');
                    if (ep.released_at) tooltipParts.push(`Released: ${String(ep.released_at).slice(0, 10)}`);
                    if (tooltipParts.length) epCard.title = tooltipParts.join(' • ');

                    const precheck = (data.selected_episode_index && Number(data.selected_episode_index) === Number(ep.ep)) ? 'checked' : '';

                    epCard.innerHTML = `
                        <input type="checkbox" class="ep-checkbox" id="ep-${ep.ep}" value="${ep.ep}" ${precheck}>
                        <div class="ep-label">
                            <span>${ep.ep}</span>
                            ${tierBadgeHtml}
                        </div>
                    `;
                    gridEl.appendChild(epCard);
                });
                logToConsole(`Loaded ${data.episodes.length} episodes for: "${data.title}"`, 'success');
            } else {
                gridEl.innerHTML = '<div style="grid-column: 1/-1; text-align: center; color: var(--text-muted);">No episodes found.</div>';
                logToConsole('No episodes found for this show.', 'warning');
            }
        }
        
        const resPanel = document.getElementById('results-panel');
        const showPanel = document.getElementById('show-panel');
        if (resPanel) resPanel.classList.add('hidden');
        if (showPanel) showPanel.classList.remove('hidden');

        const btnBack = document.getElementById('btn-back-to-results');
        if (btnBack) {
            if (lastSearchResults && lastSearchResults.length > 1) {
                btnBack.classList.remove('hidden');
            } else {
                btnBack.classList.add('hidden');
            }
        }
    } catch (e) {
        showLoading(false);
        logToConsole(`Detail parsing error: ${e.message}`, 'error');
    }
}

// Queue Action Functions
async function retryErrorDownloads() {
    const errorJobs = Object.values(activeDownloadsState).filter(job => job.status === 'failed' || job.status === 'error');
    if (errorJobs.length === 0) {
        logToConsole('No failed downloads to retry.', 'info');
        return;
    }
    
    let count = 0;
    for (const job of errorJobs) {
        if (!job.show_id || !job.subdomain) {
            logToConsole(`Cannot retry EP ${job.episode} - missing metadata.`, 'warning');
            continue;
        }
        try {
            await fetch('/api/download', {
                method: 'POST',
                headers: getDownloadRequestHeaders(job.subdomain),
                body: JSON.stringify({
                    id: job.show_id,
                    subdomain: job.subdomain,
                    slug: job.slug || '',
                    provider: job.provider || '',
                    show_title: job.show_title,
                    cover: job.cover || '',
                    episodes: [job.episode]
                })
            });
            count++;
        } catch (e) {
            console.error('Retry failed:', e);
        }
    }
    if (count > 0) logToConsole(`Enqueued ${count} failed episode(s) for retry.`, 'info');
}

async function removeCompleteDownloads() {
    try {
        const res = await fetch('/api/queue/clear_completed', { method: 'POST' });
        if (res.ok) {
            logToConsole('Cleared completed downloads from queue.', 'success');
        } else {
            logToConsole('ERROR: Backend did not understand the request. Did you forget to restart the Python server?', 'error');
        }
    } catch (e) {
        logToConsole('Failed to clear completed downloads.', 'error');
    }
}

async function clearAllDownloads() {
    try {
        const res = await fetch('/api/queue/clear_all', { method: 'POST' });
        if (res.ok) {
            logToConsole('Forcefully stopped and cleared all active downloads.', 'warning');
        } else {
            logToConsole('ERROR: Backend did not understand the request. Did you forget to restart the Python server?', 'error');
        }
    } catch (e) {
        logToConsole('Failed to clear queue.', 'error');
    }
}

// Queue Downloads (never silently skips selected episodes)
async function enqueueEpisodesList(episodes) {
    if (!currentSubdomain || !currentId) {
        logToConsole('No drama selected.', 'warning');
        return;
    }
    if (!episodes || episodes.length === 0) {
        logToConsole('Please select at least one episode to download.', 'warning');
        return;
    }
    const sortedEps = episodes.map(n => parseInt(n, 10)).filter(n => !isNaN(n)).sort((a, b) => a - b);
    logToConsole(`Enqueuing download for ${sortedEps.length} episode(s)...`, 'info');
    try {
        const payload = {
            subdomain: currentSubdomain,
            id: currentId,
            slug: currentSlug,
            provider: currentProvider,
            show_title: currentTitle,
            original_title: currentOriginalTitle,
            description: currentDescription,
            cover: currentCover || '',
            episodes: sortedEps
        };
        const proxyEnabledEl = document.getElementById('enable-proxy');
        const proxyUrlEl = document.getElementById('proxy-url');
        if (proxyEnabledEl && proxyEnabledEl.checked && proxyUrlEl && proxyUrlEl.value.trim() !== '') {
            payload.proxy = proxyUrlEl.value.trim();
        }
        const response = await fetch('/api/download', {
            method: 'POST',
            headers: getDownloadRequestHeaders(currentSubdomain),
            body: JSON.stringify(payload)
        });
        if (!response.ok) {
            const err = await response.json();
            throw new Error(err.detail || 'Download request failed.');
        }
        logToConsole(`Successfully enqueued ${sortedEps.length} episode(s) for download.`, 'success');
    } catch (e) {
        logToConsole(`Download error: ${e.message}`, 'error');
    }
}

async function startSelectedDownloads() {
    if (!currentSubdomain || !currentId) {
        logToConsole('No drama selected.', 'warning');
        return;
    }
    const checkedBoxes = document.querySelectorAll('.ep-checkbox:checked');
    if (checkedBoxes.length === 0) {
        logToConsole('Please select at least one episode to download.', 'warning');
        return;
    }
    const episodes = Array.from(checkedBoxes).map(cb => parseInt(cb.value, 10));
    await enqueueEpisodesList(episodes);
}

// WebSocket Connection Management
function connectWebSocket() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws`;
    
    logToConsole('Connecting to status notification server...', 'info');
    ws = new WebSocket(wsUrl);
    
    ws.onopen = () => {
        const indicator = document.querySelector('#ws-status .status-indicator');
        const label = document.querySelector('#ws-status .status-label');
        if (indicator) indicator.className = 'status-indicator connected';
        if (label) label.innerText = 'Connected';
        logToConsole('Status connection established.', 'success');
        syncSavedCookiesToBackend();
    };
    
    ws.onclose = () => {
        const indicator = document.querySelector('#ws-status .status-indicator');
        const label = document.querySelector('#ws-status .status-label');
        if (indicator) indicator.className = 'status-indicator disconnected';
        if (label) label.innerText = 'Disconnected';
        logToConsole('Status connection lost. Reconnecting in 3 seconds...', 'warning');
        setTimeout(connectWebSocket, 3000);
    };
    
    ws.onerror = (e) => {
        console.error('WebSocket Error:', e);
    };
    
    ws.onmessage = (event) => {
        try {
            const msg = JSON.parse(event.data);
            if (msg.type === 'init' || msg.type === 'queue_sync') {
                activeDownloadsState = msg.downloads || {};
                renderDownloadQueue();
            } else if (msg.type === 'update_progress') {
                const wrap = document.getElementById('update-progress-wrap');
                const bar = document.getElementById('update-progress-bar');
                const msgEl = document.getElementById('update-progress-msg');
                const pctEl = document.getElementById('update-progress-pct');
                if (wrap) wrap.style.display = 'block';
                if (bar) bar.style.width = `${msg.percent || 0}%`;
                if (msgEl && msg.message) msgEl.innerText = msg.message;
                if (pctEl) pctEl.innerText = `${msg.percent || 0}%`;
            } else if (msg.type === 'progress') {
                const prevStatus = activeDownloadsState[msg.job_id]?.status;
                activeDownloadsState[msg.job_id] = msg.data;
                
                // Print progress changes to UI console log
                if (prevStatus !== msg.data.status || msg.data.status === 'completed' || msg.data.status === 'failed' || msg.data.status === 'cancelled') {
                    if (msg.data.status === 'completed') {
                        logToConsole(`[EP ${msg.data.episode}] ${msg.data.message}`, 'success');
                    } else if (msg.data.status === 'failed') {
                        const diag = msg.data.http_status ? ` (HTTP ${msg.data.http_status})` : '';
                        logToConsole(`[EP ${msg.data.episode}] ${msg.data.message}${diag}`, 'error');
                    } else if (msg.data.status === 'cancelled') {
                        logToConsole(`[EP ${msg.data.episode}] Cancelled`, 'warning');
                    } else {
                        logToConsole(`[EP ${msg.data.episode}] status changed to: ${msg.data.status}`, 'info');
                    }
                }
                
                updateQueueCard(msg.job_id, msg.data);
                updateCounters();
            }
        } catch (err) {
            console.error('Error processing WebSocket message:', err);
        }
    };
}

// Dynamic Counter Updates (Active, Error & Done Badges)
function updateCounters() {
    const jobs = Object.values(activeDownloadsState);
    const activeCount = jobs.filter(j => j.status === 'loading' || j.status === 'downloading').length;
    const errorCount = jobs.filter(j => j.status === 'failed' || j.status === 'error').length;
    const doneCount = jobs.filter(j => j.status === 'completed').length;
    
    const counterEl = document.getElementById('queue-counter');
    if (counterEl) {
        counterEl.innerText = `${activeCount} Active`;
    }
    
    const errorCounterEl = document.getElementById('queue-error-counter');
    if (errorCounterEl) {
        errorCounterEl.innerText = `${errorCount} Error`;
        if (errorCount > 0) {
            errorCounterEl.classList.add('has-errors');
        } else {
            errorCounterEl.classList.remove('has-errors');
        }
    }
    
    const doneCounterEl = document.getElementById('queue-done-counter');
    if (doneCounterEl) {
        doneCounterEl.innerText = `${doneCount} Done`;
    }
}

// Group active download jobs by movie
function getMoviesFromState() {
    const movies = {};
    Object.entries(activeDownloadsState).forEach(([jobId, job]) => {
        if (!job) return;
        const rawKey = job.show_id || job.show_title || 'movie';
        const key = rawKey.toString().replace(/[^a-zA-Z0-9_\u4e00-\u9fa5]/g, '_');
        if (!movies[key]) {
            movies[key] = {
                key: key,
                title: job.show_title || 'Unknown Movie',
                cover: (job.cover || '').split('|')[0].trim(),
                subdomain: job.subdomain || '',
                save_path: job.save_path || '',
                total: 0,
                downloading: 0,
                done: 0,
                error: 0,
                loading: 0,
                activeMessage: '',
                sumProgress: 0
            };
        }
        const m = movies[key];
        m.total++;
        if (job.save_path && !m.save_path) m.save_path = job.save_path;
        if (job.cover && !m.cover) m.cover = job.cover.split('|')[0].trim();
        
        if (job.status === 'completed') {
            m.done++;
            m.sumProgress += 100;
        } else if (job.status === 'failed' || job.status === 'error' || job.status === 'cancelled') {
            m.error++;
            m.sumProgress += (job.progress || 0);
            if (job.message && !m.lastErrorMessage) {
                m.lastErrorMessage = `EP ${job.episode}: ${job.message}`;
            }
        } else if (job.status === 'downloading') {
            m.downloading++;
            m.sumProgress += (job.progress || 0);
            if (job.message && !m.activeMessage) {
                m.activeMessage = `EP ${job.episode}: ${job.message}`;
            }
        } else {
            m.loading++;
            m.sumProgress += (job.progress || 0);
            if (!m.activeMessage) {
                m.activeMessage = `EP ${job.episode} queued`;
            }
        }
    });
    return movies;
}

// Render Download Queue (Grouped strictly by Movie)
function renderDownloadQueue() {
    const listEl = document.getElementById('active-queue-list');
    if (!listEl) return;
    
    const movies = getMoviesFromState();
    const movieKeys = Object.keys(movies);
    
    if (movieKeys.length === 0) {
        listEl.innerHTML = `
            <div class="empty-state" id="queue-empty-state">
                <i class="fa-solid fa-download"></i>
                <p>No active downloads</p>
            </div>
        `;
        updateCounters();
        return;
    }
    
    const emptyState = document.getElementById('queue-empty-state');
    if (emptyState) emptyState.remove();
    
    movieKeys.forEach(key => {
        createOrUpdateMovieCard(movies[key], listEl);
    });
    
    // Remove cards for movies no longer in state
    const existingCards = listEl.querySelectorAll('.movie-queue-card');
    existingCards.forEach(card => {
        const k = card.id.replace('movie-card-', '');
        if (!movies[k]) {
            card.remove();
        }
    });
    
    updateCounters();
}

function createOrUpdateMovieCard(m, listEl) {
    const cardId = `movie-card-${m.key}`;
    let card = document.getElementById(cardId);
    
    const progressPercent = m.total > 0 ? Math.min(100, Math.round(m.sumProgress / m.total)) : 0;
    let statusClass = 'loading';
    let statusText = 'QUEUED';
    
    if (m.done === m.total && m.total > 0) {
        statusClass = 'completed';
        statusText = 'DONE';
    } else if (m.downloading > 0) {
        statusClass = 'downloading';
        statusText = 'DOWNLOADING';
    } else if (m.error > 0 && m.downloading === 0 && m.loading === 0) {
        statusClass = 'failed';
        statusText = 'ERROR';
    } else if (m.loading > 0) {
        statusClass = 'loading';
        statusText = 'QUEUED';
    }
    
    let msgText = m.activeMessage;
    if (!msgText) {
        if (m.done === m.total && m.total > 0) {
            msgText = 'Completed';
        } else if (m.lastErrorMessage && m.downloading === 0 && m.loading === 0) {
            msgText = m.lastErrorMessage;
        } else {
            msgText = `${m.done}/${m.total} episodes completed`;
        }
    }
    
    const safeTitle = m.title || 'Untitled Show';
    
    if (!card) {
        card = document.createElement('div');
        card.id = cardId;
        card.className = `queue-card movie-queue-card ${statusClass}`;
        
        card.innerHTML = `
            <div class="queue-card-header" style="display: flex; justify-content: space-between; align-items: center; gap: 10px;">
                <div style="display: flex; gap: 10px; align-items: center; min-width: 0; flex: 1;">
                    ${m.cover ? `
                        <div style="position: relative; width: 38px; height: 50px; flex-shrink: 0; border-radius: 6px; overflow: hidden; border: 1px solid rgba(255,255,255,0.12); background: #0f172a;">
                            <img src="${m.cover}" referrerpolicy="no-referrer" onerror="if(!this.dataset.proxied && this.src){this.dataset.proxied='true';this.src='/api/proxy_image?url='+encodeURIComponent(this.src);}else{this.style.display='none';}" style="width: 100%; height: 100%; object-fit: cover;" alt="Cover">
                        </div>
                    ` : `
                        <div style="width: 38px; height: 50px; flex-shrink: 0; border-radius: 6px; border: 1px solid var(--border-color); background: rgba(255,255,255,0.04); display: flex; align-items: center; justify-content: center; color: var(--text-muted); font-size: 16px;">
                            <i class="fa-solid fa-film"></i>
                        </div>
                    `}
                    <div style="min-width: 0; flex: 1;">
                        <div class="queue-card-title movie-title" style="font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;" title="${safeTitle}">
                            ${safeTitle}
                        </div>
                        <div class="movie-meta text-muted" style="font-size: 11px; margin-top: 2px;">
                            ${m.subdomain ? `<span class="badge" style="font-size: 10px; padding: 2px 6px;">${m.subdomain}</span> ` : ''}
                            <span class="movie-total-badge">${m.total} Total EPs</span>
                        </div>
                    </div>
                </div>
                <div style="display: flex; align-items: center; gap: 8px; flex-shrink: 0;">
                    <span class="queue-card-status movie-status ${statusClass}">${statusText}</span>
                    <button class="btn btn-outline btn-xs movie-folder-btn" style="${m.save_path ? 'display: inline-flex;' : 'display: none;'} align-items: center; gap: 4px; padding: 4px 8px;" type="button" title="Open Download Folder">
                        <i class="fa-solid fa-folder-open"></i> Open
                    </button>
                </div>
            </div>

            <!-- Episode Counters: Download, Error, Done -->
            <div class="movie-queue-stats" style="display: flex; gap: 6px; margin: 6px 0; align-items: center; flex-wrap: wrap;">
                <span class="badge badge-downloading" style="background: rgba(59, 130, 246, 0.15); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.3); font-size: 11px; padding: 3px 8px; border-radius: 6px; display: inline-flex; align-items: center; gap: 5px;">
                    <i class="fa-solid fa-arrow-down ${m.downloading > 0 ? 'fa-bounce' : ''}"></i>
                    <span><b class="stat-downloading">${m.downloading}</b> Download</span>
                </span>
                <span class="badge badge-done" style="background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); font-size: 11px; padding: 3px 8px; border-radius: 6px; display: inline-flex; align-items: center; gap: 5px;">
                    <i class="fa-solid fa-check"></i>
                    <span><b class="stat-done">${m.done}</b> Done</span>
                </span>
                <span class="badge badge-error" style="background: rgba(239, 68, 68, 0.15); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.3); font-size: 11px; padding: 3px 8px; border-radius: 6px; display: inline-flex; align-items: center; gap: 5px;">
                    <i class="fa-solid fa-circle-exclamation"></i>
                    <span><b class="stat-error">${m.error}</b> Error</span>
                </span>
                <span class="movie-progress-num" style="font-size: 11px; color: var(--text-muted); margin-left: auto;">
                    ${m.done}/${m.total} EPs (${progressPercent}%)
                </span>
            </div>

            <!-- Overall Movie Progress Bar -->
            <div class="progress-bar-container" style="height: 6px; border-radius: 3px; background: rgba(255, 255, 255, 0.06); overflow: hidden;">
                <div class="progress-bar movie-progress-bar" style="width: ${progressPercent}%; height: 100%; transition: width 0.3s ease;"></div>
            </div>

            <!-- Message & Percentage -->
            <div class="queue-card-message" style="display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--text-secondary); margin-top: 2px; padding-right: 0;">
                <span class="movie-msg-text" style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 80%;">${msgText}</span>
                <span class="movie-percent-text" style="font-weight: 600; color: var(--text-primary); font-size: 11px;">${progressPercent}%</span>
            </div>
        `;
        
        const folderBtn = card.querySelector('.movie-folder-btn');
        if (folderBtn) {
            folderBtn.onclick = () => openFolder(m.save_path);
        }
        
        listEl.appendChild(card);
    } else {
        card.className = `queue-card movie-queue-card ${statusClass}`;
        
        const statusEl = card.querySelector('.movie-status');
        if (statusEl) {
            statusEl.className = `queue-card-status movie-status ${statusClass}`;
            statusEl.innerText = statusText;
        }
        
        const dlStatEl = card.querySelector('.stat-downloading');
        if (dlStatEl) dlStatEl.innerText = m.downloading;
        
        const doneStatEl = card.querySelector('.stat-done');
        if (doneStatEl) doneStatEl.innerText = m.done;
        
        const errStatEl = card.querySelector('.stat-error');
        if (errStatEl) errStatEl.innerText = m.error;
        
        const progNumEl = card.querySelector('.movie-progress-num');
        if (progNumEl) progNumEl.innerText = `${m.done}/${m.total} EPs (${progressPercent}%)`;
        
        const barEl = card.querySelector('.movie-progress-bar');
        if (barEl) barEl.style.width = `${progressPercent}%`;
        
        const msgEl = card.querySelector('.movie-msg-text');
        if (msgEl) msgEl.innerText = msgText;
        
        const pctEl = card.querySelector('.movie-percent-text');
        if (pctEl) pctEl.innerText = `${progressPercent}%`;
        
        const folderBtn = card.querySelector('.movie-folder-btn');
        if (folderBtn) {
            if (m.save_path) {
                folderBtn.style.display = 'inline-flex';
                folderBtn.onclick = () => openFolder(m.save_path);
            } else {
                folderBtn.style.display = 'none';
            }
        }
    }
}

async function openFolder(path) {
    if (!path) return;
    try {
        await fetch('/api/open_folder', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({path: path})
        });
    } catch (e) {
        console.error("Failed to open folder:", e);
    }
}

function updateQueueCard(jobId, data) {
    renderDownloadQueue();
}

// Cloudflare Cookies Modal Handler
function initCookiesSettings() {
    const cookiesModal = document.getElementById('cookies-modal');
    const btnCookies = document.getElementById('btn-cookies');
    const btnClose = document.getElementById('btn-close-cookies');
    const btnCancel = document.getElementById('btn-cancel-cookies');
    const btnSave = document.getElementById('btn-save-cookies');
    const btnOpenSelected = document.getElementById('btn-open-selected-sub');
    
    const selectSub = document.getElementById('cookie-subdomain');
    const textareaCookie = document.getElementById('cookie-string');
    const inputUA = document.getElementById('user-agent-string');
    
    if (!cookiesModal) return;

    if (btnOpenSelected && selectSub) {
        btnOpenSelected.addEventListener('click', () => {
            const sub = selectSub.value;
            const targetOrigin = sub === 'toonspace' ? 'https://toon.space' : `https://${sub}.dramafren.org`;
            window.open(targetOrigin, '_blank');
        });
    }

    if (btnCookies) {
        btnCookies.addEventListener('click', () => {
            cookiesModal.classList.remove('hidden');
            loadSelectedCookies();
        });
    }
    
    const closeModal = () => cookiesModal.classList.add('hidden');
    if (btnClose) btnClose.addEventListener('click', closeModal);
    if (btnCancel) btnCancel.addEventListener('click', closeModal);
    
    if (selectSub) {
        selectSub.addEventListener('change', loadSelectedCookies);
    }
    
    function loadSelectedCookies() {
        if (!selectSub || !textareaCookie || !inputUA) return;
        const sub = selectSub.value;
        const savedCookie = localStorage.getItem(`df_cookie_${sub}`) || '';
        let savedUA = localStorage.getItem(`df_ua_${sub}`) || '';
        
        if (!savedUA) {
            savedUA = navigator.userAgent;
        }
        
        if (sub === 'toonspace') {
            textareaCookie.placeholder = "Bearer eyJ... or localStorage.getItem('CapacitorStorage._ts_token') or _ts_token=...";
            textareaCookie.value = savedCookie || '';
        } else {
            textareaCookie.placeholder = 'cf_clearance=xxxxxx; ...';
            textareaCookie.value = savedCookie || 'cf_clearance=';
        }
        inputUA.value = savedUA;
        
        const guideLink = document.getElementById('cookie-guide-link');
        const domainHost = sub === 'toonspace' ? 'toon.space' : `${sub}.dramafren.org`;
        if (guideLink) {
            guideLink.href = `https://${domainHost}`;
            guideLink.innerText = domainHost;
        }
    }
    
    function showSaveStatus(message, isError = false) {
        const statusEl = document.getElementById('cookie-save-status');
        if (!statusEl) return;
        
        statusEl.innerText = message;
        statusEl.style.color = isError ? 'var(--accent-red)' : 'var(--accent-green)';
        statusEl.style.opacity = '1';
        
        setTimeout(() => {
            statusEl.style.opacity = '0';
        }, 2000);
    }
    
    if (btnSave && selectSub && textareaCookie && inputUA) {
        btnSave.addEventListener('click', async () => {
            const sub = selectSub.value;
            const cookieVal = textareaCookie.value.trim();
            const uaVal = inputUA.value.trim();
            
            if (cookieVal && cookieVal !== 'cf_clearance=') {
                localStorage.setItem(`df_cookie_${sub}`, cookieVal);
            } else {
                localStorage.removeItem(`df_cookie_${sub}`);
            }
            
            if (uaVal) {
                localStorage.setItem(`df_ua_${sub}`, uaVal);
            } else {
                localStorage.removeItem(`df_ua_${sub}`);
            }
            
            try {
                const res = await fetch('/api/cookies', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        subdomain: sub,
                        cookie: cookieVal === 'cf_clearance=' ? '' : cookieVal,
                        user_agent: uaVal || null
                    })
                });
                
                if (res.ok) {
                    logToConsole(`Successfully updated Cloudflare cookies for subdomain "${sub}".`, 'success');
                    showSaveStatus("Saved successfully!");
                } else {
                    throw new Error('Failed to update cookies on server.');
                }
            } catch (err) {
                logToConsole(`Error saving cookies: ${err.message}`, 'error');
                showSaveStatus("Error saving!", true);
            }
        });
    }
    
    // Sync saved cookies on load if any
    syncSavedCookiesToBackend();
}

// AI Pipeline Settings Modal
const btnOpenSettings = document.getElementById('btn-open-settings');
const settingsModal = document.getElementById('settingsModal');
const closeSettingsBtn = document.getElementById('closeSettingsBtn');
const saveSettingsBtn = document.getElementById('saveSettingsBtn');

if (btnOpenSettings && settingsModal) {
    btnOpenSettings.addEventListener('click', () => {
        settingsModal.classList.add('active');
        fetch('/api/settings')
            .then(r => r.json())
            .then(data => {
                const keyInput = document.getElementById('geminiKey');
                if (keyInput) keyInput.value = data.gemini_key || '';
            })
            .catch(() => {});
    });
}

if (closeSettingsBtn && settingsModal) {
    closeSettingsBtn.addEventListener('click', () => {
        settingsModal.classList.remove('active');
    });
}

if (saveSettingsBtn && settingsModal) {
    saveSettingsBtn.addEventListener('click', async () => {
        const keyInput = document.getElementById('geminiKey');
        const gemini_key = keyInput ? keyInput.value.trim() : '';
        fetch('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ gemini_key })
        }).then(() => {
            settingsModal.classList.remove('active');
            logToConsole('Settings updated successfully.', 'success');
        }).catch(err => {
            logToConsole(`Failed to save settings: ${err.message}`, 'error');
        });
    });
}

// ==========================================
// SYSTEM UPDATE & VERSION MANAGEMENT (FREE EDITION)
// ==========================================
let latestUpdateData = null;

async function loadUpdateStatus(silent = false) {
    try {
        const res = await fetch('/api/update/status');
        if (!res.ok) return;
        const data = await res.json();
        const curVerEl = document.getElementById('update-current-ver');
        const latestVerEl = document.getElementById('update-latest-ver');
        const ytdlpEl = document.getElementById('update-ytdlp-ver');
        const lastTimeEl = document.getElementById('update-last-time');
        const urlInput = document.getElementById('update-manifest-url');

        if (curVerEl && data.current_version) {
            curVerEl.innerText = 'v' + data.current_version.replace(/^v/i, '');
        }
        if (latestVerEl && data.current_version && !latestUpdateData) {
            latestVerEl.innerText = 'v' + data.current_version.replace(/^v/i, '');
        }
        if (ytdlpEl) {
            ytdlpEl.innerText = `yt-dlp: ${data.ytdlp_version || 'installed'}`;
        }
        if (lastTimeEl) {
            lastTimeEl.innerText = data.updated_at ? `Updated: ${data.updated_at}` : 'Ready to check';
        }
        if (urlInput && data.manifest_url && !urlInput.value) {
            urlInput.value = data.manifest_url;
        }
    } catch (e) {
        if (!silent) console.error('Failed to load update status:', e);
    }
}

async function checkSystemUpdate(silent = false) {
    const btnCheck = document.getElementById('btn-run-check-update');
    const banner = document.getElementById('update-status-banner');
    const changelogBox = document.getElementById('update-changelog-box');
    const latestVerEl = document.getElementById('update-latest-ver');
    const notifyDot = document.getElementById('update-notify-dot');
    const urlInput = document.getElementById('update-manifest-url');

    const customUrl = urlInput ? urlInput.value.trim() : '';

    if (btnCheck && !silent) {
        btnCheck.disabled = true;
        btnCheck.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Checking...';
    }
    if (banner && !silent) {
        banner.style.background = 'rgba(56, 189, 248, 0.1)';
        banner.style.borderColor = 'rgba(56, 189, 248, 0.25)';
        banner.innerHTML = '<i class="fa-solid fa-spinner fa-spin" style="color: #38bdf8;"></i> Checking remote server for updates...';
    }

    try {
        const res = await fetch('/api/update/check', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ manifest_url: customUrl || null })
        });
        const data = await res.json();
        latestUpdateData = data;

        if (latestVerEl && data.latest_version) {
            latestVerEl.innerText = 'v' + String(data.latest_version).replace(/^v/i, '');
        }

        if (data.update_available) {
            if (notifyDot) notifyDot.style.display = 'block';
            if (banner) {
                banner.style.background = 'rgba(16, 185, 129, 0.14)';
                banner.style.borderColor = 'rgba(16, 185, 129, 0.4)';
                banner.innerHTML = `<i class="fa-solid fa-circle-arrow-up" style="color: #34d399;"></i> <b>New Update Available (v${data.latest_version})!</b> Click <b>Update Now</b> below to install directly on your PC.`;
            }
            if (changelogBox && data.changelog) {
                changelogBox.style.display = 'block';
                changelogBox.innerText = data.changelog;
            }
            logToConsole(`New update available: v${data.latest_version}`, 'success');
        } else if (data.status === 'warning') {
            if (banner && !silent) {
                banner.style.background = 'rgba(245, 158, 11, 0.12)';
                banner.style.borderColor = 'rgba(245, 158, 11, 0.35)';
                banner.innerHTML = `<i class="fa-solid fa-triangle-exclamation" style="color: #fbbf24;"></i> ${data.message}`;
            }
        } else {
            if (notifyDot) notifyDot.style.display = 'none';
            if (banner && !silent) {
                banner.style.background = 'rgba(16, 185, 129, 0.1)';
                banner.style.borderColor = 'rgba(16, 185, 129, 0.3)';
                banner.innerHTML = `<i class="fa-solid fa-circle-check" style="color: #34d399;"></i> You are running the latest version (<b>v${data.current_version}</b>). You can still click <b>Update Now</b> to refresh core extractors (yt-dlp).`;
            }
            if (changelogBox && data.changelog && !silent) {
                changelogBox.style.display = 'block';
                changelogBox.innerText = data.changelog;
            }
        }
    } catch (e) {
        if (banner && !silent) {
            banner.style.background = 'rgba(239, 68, 68, 0.12)';
            banner.style.borderColor = 'rgba(239, 68, 68, 0.35)';
            banner.innerHTML = `<i class="fa-solid fa-circle-exclamation" style="color: #f87171;"></i> Update check error: ${e.message}`;
        }
    } finally {
        if (btnCheck && !silent) {
            btnCheck.disabled = false;
            btnCheck.innerHTML = '<i class="fa-solid fa-rotate"></i> Check Now';
        }
    }
}

async function applySystemUpdate() {
    const btnApply = document.getElementById('btn-apply-update');
    const btnCheck = document.getElementById('btn-run-check-update');
    const btnRestart = document.getElementById('btn-restart-after-update');
    const banner = document.getElementById('update-status-banner');
    const progressWrap = document.getElementById('update-progress-wrap');
    const progressBar = document.getElementById('update-progress-bar');
    const progressMsg = document.getElementById('update-progress-msg');
    const progressPct = document.getElementById('update-progress-pct');
    const urlInput = document.getElementById('update-manifest-url');

    const customUrl = urlInput ? urlInput.value.trim() : '';

    if (btnApply) {
        btnApply.disabled = true;
        btnApply.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Updating...';
    }
    if (btnCheck) btnCheck.disabled = true;
    if (progressWrap) progressWrap.style.display = 'block';
    if (progressBar) progressBar.style.width = '5%';
    if (progressMsg) progressMsg.innerText = 'Starting system update...';
    if (progressPct) progressPct.innerText = '5%';

    logToConsole('Starting in-place system & extractor update...', 'info');

    try {
        const payload = {
            manifest_url: customUrl || (latestUpdateData && latestUpdateData.manifest_url) || null,
            download_url: (customUrl.endsWith('.zip') ? customUrl : (latestUpdateData && latestUpdateData.download_url)) || null,
            target_version: (latestUpdateData && latestUpdateData.latest_version) || null,
            update_deps: true
        };

        const res = await fetch('/api/update/apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await res.json();

        if (res.ok && data.status === 'success') {
            if (banner) {
                banner.style.background = 'rgba(16, 185, 129, 0.15)';
                banner.style.borderColor = 'rgba(16, 185, 129, 0.4)';
                const stepsHtml = (data.steps && data.steps.length) ? '<br><small style="color:#94a3b8;">• ' + data.steps.join('<br>• ') + '</small>' : '';
                banner.innerHTML = `<i class="fa-solid fa-circle-check" style="color: #34d399;"></i> <b>${data.message}</b>${stepsHtml}`;
            }
            if (btnRestart) btnRestart.style.display = 'inline-flex';
            logToConsole(`System update completed (v${data.version}).`, 'success');
            await loadUpdateStatus(true);
        } else {
            throw new Error(data.message || 'Update failed.');
        }
    } catch (e) {
        if (banner) {
            banner.style.background = 'rgba(239, 68, 68, 0.15)';
            banner.style.borderColor = 'rgba(239, 68, 68, 0.4)';
            banner.innerHTML = `<i class="fa-solid fa-circle-exclamation" style="color: #f87171;"></i> Update error: ${e.message}`;
        }
        logToConsole(`Update failed: ${e.message}`, 'error');
    } finally {
        if (btnApply) {
            btnApply.disabled = false;
            btnApply.innerHTML = '<i class="fa-solid fa-download"></i> Update Now';
        }
        if (btnCheck) btnCheck.disabled = false;
    }
}

async function restartUpdatedApp() {
    const btnRestart = document.getElementById('btn-restart-after-update');
    if (btnRestart) {
        btnRestart.disabled = true;
        btnRestart.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Restarting...';
    }
    logToConsole('Restarting backend server to apply updates...', 'system');
    try {
        await fetch('/api/update/restart', { method: 'POST' });
    } catch (e) {}
    setTimeout(() => {
        window.location.reload();
    }, 2200);
}

document.addEventListener('DOMContentLoaded', () => {
    const btnOpenUpdate = document.getElementById('btn-check-update');
    const updateModal = document.getElementById('updateModal');
    const closeUpdateBtn = document.getElementById('closeUpdateBtn');
    const btnRunCheck = document.getElementById('btn-run-check-update');
    const btnApplyUpdate = document.getElementById('btn-apply-update');
    const btnRestartApp = document.getElementById('btn-restart-after-update');

    if (btnOpenUpdate && updateModal) {
        btnOpenUpdate.addEventListener('click', () => {
            updateModal.classList.add('active');
            loadUpdateStatus();
        });
    }
    if (closeUpdateBtn && updateModal) {
        closeUpdateBtn.addEventListener('click', () => {
            updateModal.classList.remove('active');
        });
    }
    if (updateModal) {
        updateModal.addEventListener('click', (e) => {
            if (e.target === updateModal) {
                updateModal.classList.remove('active');
            }
        });
    }
    if (btnRunCheck) {
        btnRunCheck.addEventListener('click', () => checkSystemUpdate(false));
    }
    if (btnApplyUpdate) {
        btnApplyUpdate.addEventListener('click', applySystemUpdate);
    }
    if (btnRestartApp) {
        btnRestartApp.addEventListener('click', restartUpdatedApp);
    }

    loadUpdateStatus(true);
});
