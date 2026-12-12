document.addEventListener('DOMContentLoaded', function () {
    const game = document.getElementById('id_game');
    const number = document.getElementById('id_question_number');
    const round = document.getElementById('id_game_round');
    const roundData = document.getElementById('question-round-ids');
    if (!game || !number || !round) return;
    const roundIds = roundData ? JSON.parse(roundData.textContent) : {};

    const updateRound = () => {
        const value = Number(number.value);
        if (!game.value || !Number.isInteger(value) || value < 1) {
            round.value = '';
            return;
        }
        const roundNumber = value <= 10 ? 1 : value <= 19 ? 2 : 3;
        round.value = roundIds[roundNumber] || '';
    };

    let suggestionRequest = 0;
    const updateAssignment = async (gameChanged) => {
        const requestId = ++suggestionRequest;
        number.disabled = !game.value;
        round.disabled = !game.value;
        if (gameChanged || !game.value) {
            number.value = '';
            round.value = '';
        }
        if (!game.value) {
            return;
        }
        if (!number.value) {
            const gameId = game.value;
            try {
                const response = await fetch(`/quiz/next-question/${gameId}/`);
                if (!response.ok) throw new Error('Unable to suggest a question number');
                const data = await response.json();
                // Ignore stale responses and preserve a number entered while waiting.
                if (requestId === suggestionRequest && game.value === gameId && !number.value) {
                    number.value = data.next_number;
                    updateRound();
                }
            } catch (error) {
                console.error('Error fetching next question number:', error);
            }
        }
    };

    game.addEventListener('change', () => updateAssignment(true));
    number.addEventListener('input', updateRound);
    number.addEventListener('blur', updateRound);
    updateAssignment(false);
});
