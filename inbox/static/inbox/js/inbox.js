// Email search autocomplete
(function () {
    const input = document.getElementById('inbox-search');
    const list = document.getElementById('email-autocomplete-list');
    if (!input || !list) return;

    const autocompleteUrl = input.dataset.autocompleteUrl;
    const detailBase = input.dataset.detailBase.replace(/\/$/, '');
    let activeIndex = -1;
    let suggestions = [];
    let debounceTimer = null;
    let controller = null;

    function closeList() {
        list.innerHTML = '';
        list.style.display = 'none';
        activeIndex = -1;
    }

    function goToEmail(item) {
        window.location.href = detailBase + '/' + item.id + '/';
    }

    function setActive(items) {
        items.forEach((el, i) => el.classList.toggle('active', i === activeIndex));
        if (items[activeIndex]) items[activeIndex].scrollIntoView({block: 'nearest'});
    }

    // Bold the typed prefix wherever a word in the suggestion starts with it
    function highlight(li, text, q) {
        const lower = text.toLowerCase();
        const needle = q.toLowerCase();
        let pos = 0;
        let i = lower.indexOf(needle);
        while (i !== -1) {
            const atWordStart = i === 0 || /[\s\-@.<]/.test(text[i - 1]);
            if (atWordStart && i >= pos) {
                li.appendChild(document.createTextNode(text.slice(pos, i)));
                const b = document.createElement('strong');
                b.textContent = text.slice(i, i + q.length);
                li.appendChild(b);
                pos = i + q.length;
            }
            i = lower.indexOf(needle, i + 1);
        }
        li.appendChild(document.createTextNode(text.slice(pos)));
    }

    function render(results, q) {
        closeList();
        suggestions = results;
        if (!results.length) return;
        results.forEach((item) => {
            const li = document.createElement('li');
            li.className = 'list-group-item list-group-item-action text-truncate';
            li.style.cursor = 'pointer';
            highlight(li, item.text, q);
            li.title = item.text;
            li.addEventListener('mousedown', function (e) {
                e.preventDefault();
                goToEmail(item);
            });
            list.appendChild(li);
        });
        list.style.display = 'block';
    }

    input.addEventListener('input', function () {
        const q = this.value.trim();
        clearTimeout(debounceTimer);
        if (controller) controller.abort();
        if (!q) {
            closeList();
            suggestions = [];
            return;
        }
        debounceTimer = setTimeout(function () {
            controller = new AbortController();
            fetch(`${autocompleteUrl}?q=${encodeURIComponent(q)}`, {signal: controller.signal})
                .then(r => r.json())
                .then(data => render(data.results || [], q))
                .catch(err => {
                    if (err.name !== 'AbortError') console.error(err);
                });
        }, 150);
    });

    input.addEventListener('keydown', function (e) {
        const items = [...list.querySelectorAll('li')];
        if (!items.length) return;
        if (e.key === 'ArrowDown') {
            e.preventDefault();
            activeIndex = Math.min(activeIndex + 1, items.length - 1);
            setActive(items);
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            activeIndex = Math.max(activeIndex - 1, 0);
            setActive(items);
        } else if (e.key === 'Enter' && activeIndex >= 0) {
            e.preventDefault();
            goToEmail(suggestions[activeIndex]);
        } else if (e.key === 'Escape') {
            closeList();
        }
    });

    document.addEventListener('click', function (e) {
        if (!list.contains(e.target) && e.target !== input) closeList();
    });
})();
// Collapsible subfolders in the sidebar - collapsed folders are remembered in localStorage
(function () {
    const items = Array.from(document.querySelectorAll('.inbox-folder-item[data-folder-pk]'));
    if (!items.length) return;

    const STORAGE_KEY = 'inbox.collapsedFolders';
    const byPk = new Map(items.map(li => [li.dataset.folderPk, li]));
    let collapsed;
    try {
        collapsed = new Set(JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]').map(String));
    } catch (e) {
        collapsed = new Set();
    }

    // Always show the open folder: expand all its parents
    const current = items.find(li => li.dataset.current);
    for (let p = current && byPk.get(current.dataset.parentPk); p; p = byPk.get(p.dataset.parentPk)) {
        collapsed.delete(p.dataset.folderPk);
    }

    function isHidden(li) {
        for (let p = byPk.get(li.dataset.parentPk); p; p = byPk.get(p.dataset.parentPk)) {
            if (collapsed.has(p.dataset.folderPk)) return true;
        }
        return false;
    }

    function render() {
        items.forEach(li => {
            li.classList.toggle('inbox-folder-hidden', isHidden(li));
            const btn = li.querySelector('.inbox-folder-toggle');
            if (btn) btn.setAttribute('aria-expanded', String(!collapsed.has(li.dataset.folderPk)));
        });
    }

    items.forEach(li => {
        const btn = li.querySelector('.inbox-folder-toggle');
        if (!btn) return;
        btn.addEventListener('click', () => {
            const pk = li.dataset.folderPk;
            if (collapsed.has(pk)) collapsed.delete(pk); else collapsed.add(pk);
            // Forget folders that no longer exist
            collapsed = new Set([...collapsed].filter(k => byPk.has(k)));
            localStorage.setItem(STORAGE_KEY, JSON.stringify([...collapsed]));
            render();
        });
    });

    render();
})();
