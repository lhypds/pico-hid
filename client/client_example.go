package main

import (
	"bytes"
	"fmt"
	"io/ioutil"
	"log"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/joho/godotenv"
)

func loadEnv() {
	err := godotenv.Load()
	if err != nil {
		log.Fatalf("Error loading .env file")
	}
}

func sendRequest(text string) {
	// The board's address; commands go to /api/control under it.
	picoHIDServerURL := strings.TrimRight(os.Getenv("PICO_HID_SERVER_URL"), "/") + "/api/control"
	fmt.Println("Sending request: `" + text + "`")

	resp, err := http.Post(picoHIDServerURL, "text/plain", bytes.NewBufferString(text))
	if err != nil {
		log.Fatalf("Request failed: %v", err)
	}
	defer resp.Body.Close()

	body, err := ioutil.ReadAll(resp.Body)
	if err != nil {
		log.Fatalf("Error reading response: %v", err)
	}

	fmt.Printf("Response: %s (%d)\n", body, resp.StatusCode)
	if resp.StatusCode != http.StatusOK {
		log.Fatalf("Request failed with status code: %d", resp.StatusCode)
	}
}

func keycodeInput(key string) {
	sendRequest("keycode=" + key)
	time.Sleep(3 * time.Second)
}

func mouseClick(x, y int) {
	sendRequest(fmt.Sprintf("mouse=CLICK(%d,%d)", x, y))
}

func mouseDoubleClick(x, y int) {
	sendRequest(fmt.Sprintf("mouse=DOUBLE_CLICK(%d,%d)", x, y))
}

func mouseRightClick(x, y int) {
	sendRequest(fmt.Sprintf("mouse=RIGHT_CLICK(%d,%d)", x, y))
}

func mouseMove(x, y int) {
	sendRequest(fmt.Sprintf("mouse=MOVE(%d,%d)", x, y))
}

// The two below take a position on the screen rather than an offset, and need
// MOUSE_ABSOLUTE=1 in the board's settings.toml.
func mouseMoveTo(x, y int) {
	sendRequest(fmt.Sprintf("mouse=MOVE_TO(%d,%d)", x, y))
}

func mouseClickAt(x, y int) {
	sendRequest(fmt.Sprintf("mouse=CLICK_AT(%d,%d)", x, y))
}

func typing(text string) {
	sendRequest("typing=" + text)
}

func startAutoMove() {
	sendRequest("automove=START")
}

func stopAutoMove() {
	sendRequest("automove=STOP")
}

func main() {
	loadEnv()
	fmt.Println("Server URL: " + os.Getenv("PICO_HID_SERVER_URL"))

	// Your code here
}
