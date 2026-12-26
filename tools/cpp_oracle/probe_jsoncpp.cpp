// Print how the system JsonCpp (the one linked by nativeQuery on the oracle
// host) styles sample values. Build: g++ -std=c++17 probe_jsoncpp.cpp -ljsoncpp
#include <jsoncpp/json/json.h>
#include <iostream>
#include <string>

int main() {
    std::string line;
    while (std::getline(std::cin, line)) {
        Json::Value root;
        Json::Reader reader;
        if (!reader.parse(line, root)) {
            std::cerr << "parse error\n";
            continue;
        }
        std::cout << "====" << root.type() << "====\n";
        std::cout << root.toStyledString();
        std::cout << "====END====\n";
    }
    return 0;
}
