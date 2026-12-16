import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

RowLayout {
    id: addressRow
    required property string address
    property int fontSize: 13
    spacing: 4

    TextEdit {
        id: addressText
        Layout.fillWidth: true
        Layout.maximumWidth: implicitWidth
        text: addressRow.address
        textFormat: TextEdit.PlainText
        color: theme.textSecondary
        font.pixelSize: addressRow.fontSize
        wrapMode: TextEdit.WrapAnywhere
        readOnly: true
        selectByMouse: true
    }
    AbstractButton {
        id: copyAddress
        objectName: "copySessionAddress"
        implicitWidth: 30
        implicitHeight: 30
        enabled: addressRow.address.length > 0
        hoverEnabled: true
        Accessible.name: "Copy address and port"
        ToolTip.visible: hovered
        ToolTip.text: "Copy address and port"
        background: Rectangle {
            radius: theme.controlRadius
            color: copyAddress.hovered ? theme.surfaceAlt : "transparent"
            border.width: copyAddress.visualFocus ? 1 : 0
            border.color: theme.borderHover
        }
        contentItem: Item {
            LineIcon { symbol: "copy"; width: 17; height: 17; anchors.centerIn: parent }
        }
        onClicked: {
            addressText.selectAll()
            addressText.copy()
            addressText.deselect()
        }
    }
    Item { Layout.fillWidth: true }
}
