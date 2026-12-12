// Delegation also covers upload widgets cloned by Django's native answer inlines.
(function () {
    const previewUrls = new Map();
    const release = field => {
        if (previewUrls.has(field)) {
            URL.revokeObjectURL(previewUrls.get(field));
            previewUrls.delete(field);
        }
    };

    document.addEventListener('change', function (event) {
        const field = event.target;
        if (!field.matches('input[type="file"][data-authoring-media]')) return;
        const container = field.closest('.authoring-media-upload');
        if (!container) return;
        const previous = container.querySelector('.authoring-upload-preview');
        if (previous) previous.remove();
        release(field);
        const file = field.files && field.files[0];
        if (!file) return;

        const isVideo = field.dataset.authoringMedia === 'video';
        const preview = document.createElement(isVideo ? 'video' : 'img');
        preview.className = 'authoring-upload-preview';
        if (isVideo) {
            preview.controls = true;
            preview.preload = 'metadata';
            preview.setAttribute('aria-label', 'Selected video preview');
        } else {
            preview.alt = 'Selected image preview';
        }
        const url = URL.createObjectURL(file);
        previewUrls.set(field, url);
        preview.src = url;
        container.appendChild(preview);
    });

    document.addEventListener('formset:removed', function () {
        for (const field of previewUrls.keys()) {
            if (!document.contains(field)) release(field);
        }
    });
})();
