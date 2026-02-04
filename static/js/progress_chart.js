console.log("ProgressChart loaded");

angular.module('boxcutApp', ['chart.js'])
.controller('ProgressChartCtrl', function ($scope) {

    const data = window.progressData || {};

    console.log("progressData:", data);

    $scope.labels = data.labels || [];

    $scope.series = [
        'Actual Weight',
        'Planned Weight'
    ];

    $scope.data = [
        data.actual || [],
        data.planned || []
    ];

    $scope.options = {
        responsive: true,
        maintainAspectRatio: false,

        legend: {
            display: true,
            labels: {
                fontColor: '#cfd6e1'
            }
        },

        scales: {
            xAxes: [{
                ticks: {
                    fontColor: '#9aa4b2'
                },
                gridLines: {
                    color: 'rgba(255,255,255,0.05)'
                }
            }],
            yAxes: [{
                ticks: {
                    fontColor: '#9aa4b2'
                },
                gridLines: {
                    color: 'rgba(255,255,255,0.05)'
                }
            }]
        }
    };
});
