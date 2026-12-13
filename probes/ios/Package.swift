// swift-tools-version:5.7
import PackageDescription

let package = Package(
    name: "PhonePilotProbe",
    platforms: [.iOS(.v12)],
    products: [
        .library(name: "PhonePilotProbe", targets: ["PhonePilotProbe"])
    ],
    targets: [
        .target(
            name: "PhonePilotProbe",
            path: "Sources/PhonePilotProbe",
            publicHeadersPath: ".",
            cSettings: [
                .define("DEBUG", .when(configuration: .debug))
            ]
        )
    ]
)
