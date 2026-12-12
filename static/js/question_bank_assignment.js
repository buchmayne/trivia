document.addEventListener('DOMContentLoaded', function () {
    const input = document.getElementById('id_question_number');
    const output = document.getElementById('assignment-round');
    const data = document.getElementById('assignment-round-names');
    if (!input || !output || !data) return;
    const names = JSON.parse(data.textContent);
    const update = () => {
        const number = Number(input.value);
        if (!Number.isInteger(number) || number < 1) {
            output.textContent = 'Enter a positive question number';
            return;
        }
        const round = number <= 10 ? 1 : number <= 19 ? 2 : 3;
        output.textContent = names[round] || `Configure round ${round} before adding this question`;
    };
    input.addEventListener('input', update);
    update();
});
