use serde_json::{json, Value};

pub const SERVER_NAME: &str = "phone_pilot";
pub const SERVER_VERSION: &str = "0.18.4";

const CORE_TOOLS_RAW: &str = include_str!("core_tools.json");

pub fn core_tools_list_result() -> Value {
    let tools: Value =
        serde_json::from_str(CORE_TOOLS_RAW).expect("valid embedded core_tools.json");
    json!({ "tools": tools })
}

pub fn build_initialize_result(protocol_version: &str) -> Value {
    json!({
        "protocolVersion": protocol_version,
        "capabilities": {
            "experimental": {},
            "prompts": { "listChanged": false },
            "resources": { "subscribe": false, "listChanged": false },
            "tools": { "listChanged": true }
        },
        "serverInfo": {
            "name": SERVER_NAME,
            "version": SERVER_VERSION
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_embedded_core_tools_schema_integrity() {
        let res = core_tools_list_result();
        let arr = res
            .get("tools")
            .and_then(|v| v.as_array())
            .expect("tools array");
        assert_eq!(arr.len(), 21);

        let names: Vec<&str> = arr
            .iter()
            .filter_map(|t| t.get("name").and_then(|n| n.as_str()))
            .collect();
        assert!(names.contains(&"phone_get_page_state"));
        assert!(names.contains(&"phone_tap_element"));
        assert!(names.contains(&"phone_discover_tools"));
        assert!(!names.contains(&"phone_mock_start"));

        for tool in arr {
            assert!(tool.get("name").and_then(|v| v.as_str()).is_some());
            assert!(tool.get("description").and_then(|v| v.as_str()).is_some());
            assert_eq!(
                tool.get("inputSchema")
                    .and_then(|s| s.get("type"))
                    .and_then(|t| t.as_str()),
                Some("object")
            );
        }
    }

    #[test]
    fn test_initialize_result_advertises_tools_list_changed() {
        let init = build_initialize_result("2024-11-05");
        assert_eq!(init["protocolVersion"], "2024-11-05");
        assert_eq!(init["serverInfo"]["name"], "phone_pilot");
        assert_eq!(init["capabilities"]["tools"]["listChanged"], true);
    }
}
