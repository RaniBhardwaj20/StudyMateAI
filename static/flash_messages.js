document.addEventListener("DOMContentLoaded", function () {

    document.querySelectorAll(
        ".flash-message, .questions-flash-message"
    ).forEach(function (message) {

        setTimeout(function () {

            message.classList.add("hide");

            setTimeout(function () {
                message.remove();
            }, 500);

        }, 4000);

    });

});
