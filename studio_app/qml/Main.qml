import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window

ApplicationWindow {
    id: root
    width: Math.min(1280, Screen.desktopAvailableWidth - 64)
    height: Math.min(860, Screen.desktopAvailableHeight - 60)
    minimumWidth: 1050; minimumHeight: 690
    visible: true
    title: "舟舟映刻"
    color: "#171a20"
    flags: platformIsMac ? Qt.Window : Qt.Window | Qt.FramelessWindowHint
    font: uiFont
    property int page: 0
    property string activeFilter: "all"
    property var avatarColors: ["#b65475", "#296de0", "#209772", "#a78032", "#8054ae", "#426380", "#317e8c", "#886b9b"]
    property bool motion: !bridge.reduceMotion
    onClosing: function(close) { close.accepted = false; bridge.hideWindow() }

    Rectangle { visible: !platformIsMac; anchors.fill: parent; color: "transparent"; border.color: "#3a404b"; radius: 12; z: 20 }
    MouseArea {
        enabled: !platformIsMac
        anchors.top: parent.top; anchors.left: parent.left; anchors.right: titleButtons.left; height: 34
        onPressed: root.startSystemMove()
        onDoubleClicked: root.visibility = root.visibility === Window.Maximized ? Window.Windowed : Window.Maximized
        z: 10
    }
    Row {
        id: titleButtons
        visible: !platformIsMac
        anchors.top: parent.top; anchors.right: parent.right; anchors.rightMargin: 8; height: 34; z: 12
        SoftButton { height: 32; width: 40; quiet: true; iconName: "minus"; onClicked: root.showMinimized(); Accessible.name: "最小化" }
        SoftButton { height: 32; width: 40; quiet: true; iconName: "square"; onClicked: root.visibility = root.visibility === Window.Maximized ? Window.Windowed : Window.Maximized; Accessible.name: "最大化" }
        SoftButton { height: 32; width: 40; quiet: true; iconName: "x"; onClicked: bridge.hideWindow(); Accessible.name: "收起到托盘" }
    }

    Rectangle {
        id: sidebar
        width: Math.max(184, Math.min(232, root.width * .156)); anchors.left: parent.left; anchors.top: parent.top; anchors.bottom: parent.bottom
        color: "#1c2028"
        Rectangle { width: 1; anchors.right: parent.right; height: parent.height; color: "#282e39" }
        Column {
            x: 24; y: 60; spacing: 8
            Text { text: "舟舟映刻"; color: "#f3f5f9"; font.pixelSize: 24; font.weight: Font.DemiBold }
            Text { text: "专注 · 稳定 · 持续录制"; color: "#8792a5"; font.pixelSize: 14 }
            Text { visible: bridge.isPreview; text: "界面预览 · 示例数据"; color: "#64748b"; font.pixelSize: 11 }
        }
        Column {
            x: 12; y: 152; width: parent.width - 24; spacing: 10
            Repeater {
                model: [{label:"录制中心", icon:"record"}, {label:"录制文件", icon:"folder"}, {label:"设置", icon:"gear-six"}]
                delegate: Button {
                    id: nav
                    required property var modelData
                    required property int index
                    width: parent.width; height: 48
                    hoverEnabled: true
                    Accessible.name: modelData.label
                    onClicked: { root.page = index; if(index === 1) bridge.refreshFiles() }
                    background: Rectangle {
                        radius: 10
                        color: root.page === nav.index ? "#253b65" : nav.hovered ? "#252b35" : "transparent"
                        Behavior on color { ColorAnimation { duration: root.motion ? 160 : 0 } }
                    }
                    contentItem: RowLayout {
                        spacing: 12
                        Image { source: "../assets/icons/" + nav.modelData.icon + "-" + (root.page === nav.index ? "blue" : "muted") + ".svg"; sourceSize.width: 21; sourceSize.height: 21; Layout.leftMargin: 13; Layout.preferredWidth: 21; Layout.preferredHeight: 21 }
                        Text { text: nav.modelData.label; font.pixelSize: 14; font.weight: root.page === nav.index ? Font.DemiBold : Font.Normal; color: root.page === nav.index ? "#e9efff" : "#a5afc1"; Layout.fillWidth: true }
                        Text { visible: nav.index === 0; text: bridge.channelCount; color: "#b9cdf6"; font.pixelSize: 14; Layout.rightMargin: 14 }
                    }
                }
            }
        }
        Column {
            anchors.bottom: parent.bottom; anchors.left: parent.left; anchors.margins: 24; spacing: 7
            width: parent.width - 48
            Text { text: "8 个独立录制通道"; color: "#c9d0dd"; font.pixelSize: 13 }
            Text { width: parent.width; wrapMode: Text.Wrap; text: "同时录制 · 独立保存 · 带声音"; color: "#707e95"; font.pixelSize: 13 }
            Text { text: "v" + productVersion; color: "#536078"; font.pixelSize: 11 }
        }
    }

    Item {
        id: main
        anchors.left: sidebar.right; anchors.right: parent.right; anchors.top: parent.top; anchors.bottom: parent.bottom
        anchors.leftMargin: 22; anchors.rightMargin: 22
        ColumnLayout {
            anchors.fill: parent; anchors.topMargin: 48; anchors.bottomMargin: 18; spacing: 16
            RowLayout {
                Layout.fillWidth: true; spacing: 16
                ColumnLayout {
                    spacing: 7
                    Text { text: root.page === 0 ? "直播录制" : root.page === 1 ? "录制文件" : "设置"; color: "#f4f6fb"; font.pixelSize: 34; font.weight: Font.DemiBold }
                    Text { text: root.page === 0 ? "支持抖音直播间链接 · 自动录制 · 独立保存 · 带声音" : root.page === 1 ? "已经安全保存的录像，随时打开查看。" : "按照你的习惯，让录制安静地继续。"; color: "#8c97ab"; font.pixelSize: 14 }
                }
                Item { Layout.fillWidth: true }
                Row {
                    visible: root.page === 0; spacing: 2
                    Repeater {
                        model: [{key:"all",label:"全部",count:bridge.channelCount}, {key:"recording",label:"录制中",count:bridge.recordingCount}, {key:"waiting",label:"等待中",count:bridge.waitingCount}]
                        delegate: SoftButton {
                            required property var modelData
                            text: modelData.label + "  " + modelData.count
                            primary: root.activeFilter === modelData.key
                            quiet: !primary; motion: root.motion
                            onClicked: { root.activeFilter = modelData.key; bridge.setFilter(modelData.key) }
                        }
                    }
                }
                SoftButton { visible: root.page === 0; text: "添加主播"; iconName: "plus"; primary: true; motion: root.motion; enabled: (bridge.channelCount < 8 || bridge.isPreview) && !bridge.closing; onClicked: addDialog.open() }
            }

            Item {
                visible: root.page === 0
                Layout.fillWidth: true; Layout.fillHeight: true
                ColumnLayout {
                    anchors.fill: parent; spacing: 0
                    Rectangle {
                        Layout.fillWidth: true; height: 38; color: "#1d222a"; radius: 8
                        Row {
                            anchors.fill: parent; anchors.leftMargin: 14
                            Text { width: parent.width * .31; height: 38; text: "#     主播名称"; color: "#8c97aa"; font.pixelSize: 14; verticalAlignment: Text.AlignVCenter }
                            Text { width: parent.width * .16; height: 38; text: "状态"; color: "#8c97aa"; font.pixelSize: 14; verticalAlignment: Text.AlignVCenter }
                            Text { width: parent.width * .16; height: 38; text: "已录制时长"; color: "#8c97aa"; font.pixelSize: 14; verticalAlignment: Text.AlignVCenter }
                            Text { width: parent.width * .15; height: 38; text: "直播分辨率"; color: "#8c97aa"; font.pixelSize: 14; verticalAlignment: Text.AlignVCenter }
                            Text { width: parent.width * .10; height: 38; text: "音频"; color: "#8c97aa"; font.pixelSize: 14; verticalAlignment: Text.AlignVCenter }
                            Text { width: parent.width * .12; height: 38; text: "操作"; color: "#8c97aa"; font.pixelSize: 14; verticalAlignment: Text.AlignVCenter }
                        }
                    }
                    ListView {
                        id: channels
                        Layout.fillWidth: true; Layout.fillHeight: true
                        clip: true; model: bridge.channelModel
                        boundsBehavior: Flickable.StopAtBounds
                        ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }
                        delegate: Rectangle {
                            id: channelRow
                            required property string channelId
                            required property string number
                            required property string name
                            required property string initial
                            required property string state
                            required property string statusLabel
                            required property string elapsed
                            required property string resolution
                            required property string audio
                            required property bool active
                            required property bool isRecording
                            required property bool isBusy
                            required property int index
                            width: channels.width
                            height: Math.max(56, Math.min(78, channels.height / 8))
                            color: bridge.selectedId === channelId ? "#202f49" : rowMouse.containsMouse ? "#1e242e" : "transparent"
                            Behavior on color { ColorAnimation { duration: root.motion ? 160 : 0 } }
                            Rectangle { anchors.left: parent.left; anchors.right: parent.right; anchors.bottom: parent.bottom; height: 1; color: "#2b313d" }
                            MouseArea { id: rowMouse; anchors.fill: parent; hoverEnabled: true; onClicked: bridge.selectChannel(channelRow.channelId) }
                            Row {
                                anchors.fill: parent; anchors.leftMargin: 14
                                Item {
                                    width: parent.width * .31; height: parent.height
                                    RowLayout {
                                        anchors.fill: parent; spacing: 12
                                        Text { text: channelRow.number; color: "#8b9ab1"; font.pixelSize: 14; Layout.preferredWidth: 24 }
                                        Rectangle {
                                            width: 40; height: 40; radius: 20; color: root.avatarColors[channelRow.index % 8]
                                            Text { anchors.centerIn: parent; text: channelRow.initial; color: "white"; font.pixelSize: 18 }
                                        }
                                        Text { text: channelRow.name; color: "#e1e7f0"; font.pixelSize: 18; font.weight: Font.Medium; elide: Text.ElideRight; Layout.fillWidth: true; Layout.rightMargin: 10 }
                                    }
                                }
                                Item {
                                    width: parent.width * .16; height: parent.height
                                    Row {
                                        anchors.verticalCenter: parent.verticalCenter; spacing: 7
                                        Rectangle {
                                            width: 8; height: 8; radius: 4; color: channelRow.isRecording ? "#ff5265" : channelRow.active ? "#7890b1" : "#687487"; anchors.verticalCenter: parent.verticalCenter
                                            SequentialAnimation on opacity { running: channelRow.isRecording && root.motion; loops: Animation.Infinite; NumberAnimation { to: .4; duration: 800 } NumberAnimation { to: 1; duration: 800 } }
                                        }
                                        Rectangle {
                                            width: statusText.implicitWidth + 16; height: 24; radius: 12
                                            color: channelRow.isRecording ? "#38252f" : "#252e3c"
                                            Text { id: statusText; anchors.centerIn: parent; text: channelRow.statusLabel; color: channelRow.isRecording ? "#ff7888" : "#a4b2c7"; font.pixelSize: 14 }
                                        }
                                    }
                                }
                                Text { width: parent.width * .16; height: parent.height; text: channelRow.elapsed; color: channelRow.active ? "#e8edf6" : "#78879e"; font.features: ({"tnum": 1}); font.pixelSize: 25; verticalAlignment: Text.AlignVCenter }
                                Text { width: parent.width * .15; height: parent.height; text: channelRow.resolution; color: "#a9b7cd"; font.pixelSize: 14; verticalAlignment: Text.AlignVCenter }
                                Text { width: parent.width * .10; height: parent.height; text: channelRow.audio; color: "#a9b7cd"; font.pixelSize: 13; verticalAlignment: Text.AlignVCenter }
                                Item {
                                    width: parent.width * .12; height: parent.height
                                    SoftButton { anchors.verticalCenter: parent.verticalCenter; text: channelRow.active ? "停止" : "开始"; iconName: channelRow.active ? "stop" : "play"; danger: channelRow.active; enabled: !channelRow.isBusy && !bridge.closing; motion: root.motion; onClicked: bridge.toggleChannel(channelRow.channelId) }
                                }
                            }
                        }
                        Text { anchors.centerIn: parent; visible: channels.count === 0; text: bridge.channelCount === 0 ? "添加一位主播，留下每一场直播。" : "这个分类中还没有通道"; color: "#718099"; font.pixelSize: 15 }
                    }
                }
            }

            Rectangle {
                visible: root.page === 0
                Layout.fillWidth: true; Layout.preferredHeight: Math.max(206, root.height * .215)
                color: "#1c212a"; radius: 10; border.color: "#2c3441"
                RowLayout {
                    anchors.fill: parent; anchors.margins: 18; spacing: 22
                    ColumnLayout {
                        Layout.fillWidth: true; spacing: 10
                        RowLayout {
                            Rectangle {
                                visible: bridge.channelCount > 0
                                width: 40; height: 40; radius: 20; color: "#b65475"
                                Text { anchors.centerIn: parent; text: (bridge.selected.name || "").slice(0,1); color: "white"; font.pixelSize: 20 }
                            }
                            Text { text: bridge.selected.name || "尚未选择主播"; color: "#edf1f8"; font.pixelSize: 21; font.weight: Font.DemiBold }
                            Rectangle {
                                visible: bridge.channelCount > 0
                                implicitWidth: selectedState.implicitWidth + 18; implicitHeight: 26; radius: 13
                                color: bridge.selected.isRecording ? "#43272f" : "#28313f"
                                Text { id: selectedState; anchors.centerIn: parent; text: bridge.selected.statusLabel || ""; color: bridge.selected.isRecording ? "#ff7888" : "#a4b2c7"; font.pixelSize: 13 }
                            }
                            Item { Layout.fillWidth: true }
                            SoftButton { visible: bridge.channelCount > 0; iconName: "trash"; quiet: true; motion: root.motion; enabled: !bridge.selected.active; onClicked: removeDialog.open(); Accessible.name: "移除所选通道" }
                        }
                        Text {
                            text: bridge.selected.message || "添加主播并开启监控后，这里会显示实时状态。"
                            color: ["error", "warning", "retrying"].indexOf(bridge.selected.state) >= 0 ? "#e0a4ae" : "#8495b0"
                            font.pixelSize: 13; wrapMode: Text.Wrap; maximumLineCount: 2
                            elide: Text.ElideRight; textFormat: Text.PlainText; Layout.fillWidth: true
                        }
                        InputField {
                            id: linkField
                            Layout.fillWidth: true
                            enabled: bridge.channelCount > 0 && !bridge.selected.active
                            placeholderText: "抖音主播主页 / 直播分享链接"
                            onEditingFinished: bridge.updateSelectedLink(text)
                        }
                        RowLayout {
                            spacing: 8
                            Text { text: "保存位置"; color: "#8997ad"; font.pixelSize: 13 }
                            Text { text: bridge.selected.outputFolder || bridge.outputDirectory; color: "#bdc9dc"; font.pixelSize: 13; elide: Text.ElideMiddle; Layout.fillWidth: true }
                            SoftButton { text: "选择文件夹"; quiet: true; implicitHeight: 30; motion: root.motion; onClicked: bridge.chooseOutput() }
                        }
                    }
                    Rectangle { Layout.fillHeight: true; width: 1; color: "#303846" }
                    ColumnLayout {
                        spacing: 11; Layout.preferredWidth: 170
                        Text { text: "整场一个 MP4 文件"; color: "#d6dfea"; font.pixelSize: 13 }
                        Text { text: "自动录制 · 保留直播声音"; color: "#7f8ea6"; font.pixelSize: 13 }
                        SoftButton { text: "打开文件夹"; iconName: "folder"; motion: root.motion; onClicked: bridge.openOutput() }
                    }
                }
            }

            Item {
                visible: root.page === 1; Layout.fillWidth: true; Layout.fillHeight: true
                ColumnLayout {
                    anchors.fill: parent; spacing: 14
                    RowLayout { Layout.fillWidth: true; Text { text: "最近保存"; color: "#b9c5d8"; font.pixelSize: 14; Layout.fillWidth: true } SoftButton { text: "刷新"; onClicked: bridge.refreshFiles() } SoftButton { text: "打开保存位置"; iconName: "folder"; onClicked: bridge.openOutput() } }
                    ListView {
                        id: fileList; Layout.fillWidth: true; Layout.fillHeight: true; clip: true; model: bridge.recentFiles
                        delegate: Rectangle {
                            required property var modelData
                            width: fileList.width; height: 70; color: "transparent"
                            Rectangle { anchors.bottom: parent.bottom; width: parent.width; height: 1; color: "#2c3441" }
                            RowLayout {
                                anchors.fill: parent; anchors.margins: 12
                                Image { source: "../assets/icons/record-muted.svg"; sourceSize.width: 24; sourceSize.height: 24 }
                                ColumnLayout { Layout.fillWidth: true; Text { text: modelData.name + " · " + modelData.fileName; color: "#dbe4f3"; font.pixelSize: 14 } Text { text: modelData.path; color: "#7889a2"; font.pixelSize: 11; elide: Text.ElideMiddle; Layout.fillWidth: true } }
                                Text { text: modelData.size; color: "#9aaac2"; font.pixelSize: 14 }
                                SoftButton { text: "打开"; onClicked: bridge.openFile(modelData.path) }
                            }
                        }
                        Text { anchors.centerIn: parent; visible: fileList.count === 0; text: "安全保存的录像会显示在这里。"; color: "#74839b"; font.pixelSize: 15 }
                    }
                }
            }

            Item {
                visible: root.page === 2; Layout.fillWidth: true; Layout.fillHeight: true
                ColumnLayout {
                    width: Math.min(680, parent.width); spacing: 24
                    Text { text: "录制与存储"; color: "#dce5f5"; font.pixelSize: 18; font.weight: Font.DemiBold }
                    Text { text: "保存位置"; color: "#8e9eb7"; font.pixelSize: 13 }
                    RowLayout { Layout.fillWidth: true; Text { text: bridge.outputDirectory; color: "#cad5e8"; font.pixelSize: 13; Layout.fillWidth: true; elide: Text.ElideMiddle } SoftButton { text: "选择文件夹"; onClicked: bridge.chooseOutput() } }
                    Rectangle { Layout.fillWidth: true; height: 1; color: "#303846" }
                    Switch { text: "打开应用时恢复上次开启的通道"; checked: bridge.resumeOnLaunch; palette.windowText: "#cbd5e6"; onToggled: bridge.setResumeOnLaunch(checked) }
                    Switch { text: "减少动态效果"; checked: bridge.reduceMotion; palette.windowText: "#cbd5e6"; onToggled: bridge.setReduceMotion(checked) }
                    Text { text: "每路独立录制画面和声音，正常连续录制不按固定时长切分。\n下播或安全停止后保存 MP4；异常中断时保留已经写入的内容。"; color: "#8698b3"; font.pixelSize: 13; lineHeight: 1.5; wrapMode: Text.Wrap; Layout.fillWidth: true }
                    Item { height: 10 }
                    SoftButton { text: "安全退出应用"; iconName: "x"; danger: true; onClicked: bridge.safeQuit() }
                }
            }
        }
    }

    Dialog {
        id: addDialog
        anchors.centerIn: parent; width: 470; modal: true; dim: true
        padding: 26
        background: Rectangle { color: "#222832"; radius: 15; border.color: "#414c5e" }
        header: Item { height: 18 }
        contentItem: ColumnLayout {
            spacing: 16
            Text { text: "添加主播"; color: "#f1f5fc"; font.pixelSize: 22; font.weight: Font.DemiBold }
            Text { text: "独立监控、独立保存，最多同时开启 8 路。"; color: "#8f9fb8"; font.pixelSize: 14 }
            InputField { id: nameInput; Layout.fillWidth: true; placeholderText: "主播名称"; maximumLength: 60 }
            InputField { id: shareInput; Layout.fillWidth: true; placeholderText: "粘贴抖音主页或直播分享链接" }
            RowLayout {
                Layout.topMargin: 8
                Item { Layout.fillWidth: true }
                SoftButton { text: "取消"; quiet: true; onClicked: addDialog.close() }
                SoftButton { text: "添加通道"; primary: true; onClicked: { if(bridge.addChannel(nameInput.text, shareInput.text)) { addDialog.close(); nameInput.clear(); shareInput.clear() } } }
            }
        }
        onOpened: nameInput.forceActiveFocus()
    }
    Dialog {
        id: removeDialog; anchors.centerIn: parent; width: 380; modal: true; padding: 24
        background: Rectangle { color: "#222832"; radius: 14; border.color: "#414c5e" }
        contentItem: ColumnLayout {
            spacing: 18
            Text { text: "移除这个通道？"; color: "#f1f4fa"; font.pixelSize: 19 }
            Text { text: "已经保存的录像会继续保留。"; color: "#8f9fb8"; font.pixelSize: 13 }
            RowLayout { Item { Layout.fillWidth: true } SoftButton { text: "取消"; onClicked: removeDialog.close() } SoftButton { text: "移除"; danger: true; onClicked: { bridge.removeSelected(); removeDialog.close() } } }
        }
    }
    Rectangle {
        id: toastBox
        anchors.horizontalCenter: main.horizontalCenter; anchors.bottom: parent.bottom; anchors.bottomMargin: 24
        width: Math.min(toastLabel.implicitWidth + 40, main.width - 40); height: toastLabel.implicitHeight + 26
        color: "#344154"; radius: 10; border.color: "#5b6f8c"; z: 100
        opacity: toastTimer.running ? 1 : 0; visible: opacity > 0
        Behavior on opacity { NumberAnimation { duration: root.motion ? 160 : 0 } }
        Text { id: toastLabel; anchors.fill: parent; anchors.margins: 13; horizontalAlignment: Text.AlignHCenter; color: "#edf3fd"; wrapMode: Text.Wrap; font.pixelSize: 13 }
        Timer { id: toastTimer; interval: 4300 }
    }
    Connections {
        target: bridge
        function onAddRequested() { addDialog.open() }
        function onToast(message) { toastLabel.text = message; toastTimer.restart() }
        function onSelectedChanged() { if(!linkField.activeFocus) linkField.text = bridge.selected.link || "" }
    }
    Shortcut { enabled: !platformIsMac; sequence: "Ctrl+N"; onActivated: bridge.showAddChannel() }
    Shortcut { enabled: !platformIsMac; sequence: "Ctrl+Q"; onActivated: bridge.safeQuit() }
    MouseArea { anchors.right: parent.right; anchors.top: parent.top; anchors.bottom: parent.bottom; width: 5; cursorShape: Qt.SizeHorCursor; onPressed: root.startSystemResize(Qt.RightEdge); z: 30 }
    MouseArea { anchors.left: parent.left; anchors.top: parent.top; anchors.bottom: parent.bottom; width: 5; cursorShape: Qt.SizeHorCursor; onPressed: root.startSystemResize(Qt.LeftEdge); z: 30 }
    MouseArea { anchors.bottom: parent.bottom; anchors.left: parent.left; anchors.right: parent.right; height: 5; cursorShape: Qt.SizeVerCursor; onPressed: root.startSystemResize(Qt.BottomEdge); z: 30 }
}
