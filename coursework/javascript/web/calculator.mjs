const examDisplay = document.querySelector('#exam-display');
const calculatorStatus = document.querySelector('#calculator-status');
const operations = {
  '+': (firstScore, secondScore) => firstScore + secondScore,
  '-': (firstScore, secondScore) => firstScore - secondScore,
  '*': (firstScore, secondScore) => firstScore * secondScore,
  '/': (firstScore, secondScore) => firstScore / secondScore,
  delta(firstScore, secondScore) {
    if (firstScore < 0 || secondScore < 0) throw new Error('Баллы должны быть неотрицательными');
    return firstScore - secondScore;
  },
};
const symbols = { '+': '+', '-': '−', '*': '×', '/': '÷', delta: 'Δ' };
let examEntry = '';
let firstScore = null;
let examOperation = null;
let evaluated = false;

function updateDisplay() {
  examDisplay.textContent = examOperation
    ? [firstScore, symbols[examOperation], examEntry].join(' ').trim()
    : examEntry || '0';
}

document.querySelector('.keypad').addEventListener('click', (event) => {
  const key = event.target.closest('button')?.dataset.value;
  if (!key) return;
  calculatorStatus.textContent = '';
  if (key === 'C') {
    examEntry = '';
    firstScore = null;
    examOperation = null;
    evaluated = false;
  } else if (key === 'DEL') {
    examEntry = examEntry.slice(0, -1);
    evaluated = false;
  } else if (key === '=') {
    if (!examOperation || examEntry === '' || examEntry === '.') return;
    try {
      const score = operations[examOperation](firstScore, Number(examEntry));
      if (!Number.isFinite(score)) throw new Error('Результат не определён');
      examEntry = String(Number(score.toPrecision(12)));
      if (examOperation === 'delta') {
        calculatorStatus.textContent = score >= 0 ? 'Ориентир достигнут' : 'До ориентира не хватает баллов';
      }
    } catch (error) {
      calculatorStatus.textContent = error.message;
      examEntry = '';
    }
    firstScore = null;
    examOperation = null;
    evaluated = true;
  } else if (Object.hasOwn(operations, key)) {
    if (examEntry !== '' && examEntry !== '.') {
      firstScore = Number(examEntry);
      examEntry = '';
    }
    if (firstScore !== null) examOperation = key;
    evaluated = false;
  } else {
    if (evaluated) examEntry = '';
    if (key !== '.' || !examEntry.includes('.')) examEntry += key;
    evaluated = false;
  }
  updateDisplay();
});
