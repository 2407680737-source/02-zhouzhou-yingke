import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Button {
    id: control
    property string iconName: ""
    property bool primary: false
    property bool danger: false
    property bool quiet: false
    property bool motion: true
    implicitHeight: 40
    implicitWidth: Math.max(40, label.implicitWidth + (text.length ? 46 : 18))
    hoverEnabled: true
    padding: 10
    focusPolicy: Qt.StrongFocus
    Accessible.name: text.length ? text : iconName
    scale: down && motion ? 0.97 : 1
    Behavior on scale { NumberAnimation { duration: control.motion ? 110 : 0; easing.type: Easing.OutCubic } }
    background: Rectangle {
        radius: 9
        color: !control.enabled ? "#20242c" : control.primary ? (control.hovered ? "#3981ff" : "#2267ed") :
               control.danger && control.hovered ? "#42262e" : control.hovered ? "#2a303b" : control.quiet ? "transparent" : "#20252e"
        border.color: control.activeFocus ? "#72a5ff" : control.primary ? "#4b88ff" : control.quiet ? "transparent" : "#343b48"
        border.width: 1
        Behavior on color { ColorAnimation { duration: control.motion ? 150 : 0 } }
    }
    contentItem: RowLayout {
        id: label
        spacing: 7
        Image {
            visible: control.iconName.length > 0
            source: "../assets/icons/" + control.iconName + (control.danger && control.iconName === "stop" ? "-red.svg" : "-light.svg")
            sourceSize.width: 18; sourceSize.height: 18
            Layout.preferredWidth: 18; Layout.preferredHeight: 18
            opacity: control.enabled ? 1 : 0.35
        }
        Text {
            visible: control.text.length > 0
            text: control.text
            color: control.enabled ? (control.primary ? "#ffffff" : "#dbe0e9") : "#677183"
            font.pixelSize: 14
            font.weight: control.primary ? Font.DemiBold : Font.Medium
            Layout.alignment: Qt.AlignVCenter
        }
    }
}
