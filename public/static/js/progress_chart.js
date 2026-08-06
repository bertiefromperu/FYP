console.log("ProgressChart loaded");

angular.module('boxcutApp', ['chart.js'])
.controller('ProgressChartCtrl', function ($scope) {

    const data = window.progressData || {};
    const weekly = window.weeklyRateData || {};

    console.log("progressData:", data);
    console.log("weeklyRateData:", weekly);

    // ---------- LINE CHART (Actual vs Planned) ----------
    const labels = data.labels || [];
    let actual = data.actual || [];
    let planned = data.planned || [];

    // IMPORTANT: Angular-Chart/Chart.js expects each dataset length to match labels length
    if (labels.length > 0) {
        if (!Array.isArray(actual) || actual.length === 0) {
            actual = new Array(labels.length).fill(null);
        } else if (actual.length < labels.length) {
            while (actual.length < labels.length) actual.push(null);
        } else if (actual.length > labels.length) {
            actual = actual.slice(0, labels.length);
        }

        if (!Array.isArray(planned) || planned.length === 0) {
            planned = new Array(labels.length).fill(null);
        } else if (planned.length < labels.length) {
            while (planned.length < labels.length) planned.push(null);
        } else if (planned.length > labels.length) {
            planned = planned.slice(0, labels.length);
        }
    }

    $scope.labels = labels;

    $scope.series = [
        'Actual Weight',
        'Planned Weight'
    ];

    $scope.data = [
        actual,
        planned
    ];

    $scope.options = {
        responsive: true,
        maintainAspectRatio: false,
        legend: {
            display: true,
            labels: { fontColor: '#cfd6e1' }
        },
        scales: {
            xAxes: [{
                ticks: { fontColor: '#9aa4b2' },
                gridLines: { color: 'rgba(255,255,255,0.05)' }
            }],
            yAxes: [{
                ticks: { fontColor: '#9aa4b2' },
                gridLines: { color: 'rgba(255,255,255,0.05)' }
            }]
        }
    };

    // ---------- BAR CHART (Weekly Rate) ----------
    const wLabels = weekly.labels || [];
    let wValues = weekly.values || [];

    // If you have labels, make sure values matches length
    if (wLabels.length > 0) {
        if (!Array.isArray(wValues) || wValues.length === 0) {
            wValues = new Array(wLabels.length).fill(0);
        } else if (wValues.length < wLabels.length) {
            while (wValues.length < wLabels.length) wValues.push(0);
        } else if (wValues.length > wLabels.length) {
            wValues = wValues.slice(0, wLabels.length);
        }
    }

    $scope.weeklyLabels = wLabels;
    $scope.weeklySeries = ['Weekly Change (kg)'];
    $scope.weeklyData = [ wValues ];

    $scope.weeklyOptions = {
        responsive: true,
        maintainAspectRatio: false,
        legend: { display: false },
        scales: {
            xAxes: [{
                ticks: { fontColor: '#9aa4b2' },
                gridLines: { color: 'rgba(255,255,255,0.05)' }
            }],
            yAxes: [{
                ticks: { fontColor: '#9aa4b2', beginAtZero: true },
                gridLines: { color: 'rgba(255,255,255,0.05)' }
            }]
        }
    };
});
