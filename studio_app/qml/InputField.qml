import QtQuick
import QtQuick.Controls

TextField {
    id: control
    implicitHeight: 40
    color: "#e4e9f1"
    placeholderTextColor: "#687386"
    selectionColor: "#315c98"
    selectedTextColor: "white"
    font.pixelSize: 13
    leftPadding: 12; rightPadding: 12
    selectByMouse: true
    background: Rectangle {
        radius: 8
        color: "#15191f"
        border.color: control.activeFocus ? "#568ffe" : "#37404e"
        border.width: 1
        Behavior on border.color { ColorAnimation { duration: 150 } }
    }
}
