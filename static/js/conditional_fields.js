document.addEventListener('DOMContentLoaded', function () {
    const questionType = document.getElementById('id_question_type');
    if (!questionType) return;

    function updateRankingFields() {
        const selected = questionType.options[questionType.selectedIndex];
        const isRanking = selected && selected.text.trim() === 'Ranking';
        document.querySelectorAll('#answers-group .form-row.field-correct_rank').forEach(row => {
            // Do not clear values or hide a validation error on an existing answer.
            row.hidden = !isRanking && !row.querySelector('.errorlist');
        });
    }

    questionType.addEventListener('change', updateRankingFields);
    document.addEventListener('formset:added', updateRankingFields);
    updateRankingFields();
});
