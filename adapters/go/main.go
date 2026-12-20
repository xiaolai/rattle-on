// Command verdict replays evidence masks in input order.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
)

func decide(mask int) (freeze, verified int, err error) {
	if mask < 0 || mask > 255 {
		return 0, 0, errors.New("expected an integer evidence mask from 0 to 255")
	}
	if mask&15 == 15 {
		freeze = 1
		if mask&240 == 240 {
			verified = 1
		}
	}
	return freeze, verified, nil
}

func replay(in io.Reader, out io.Writer) error {
	var masks []*int
	dec := json.NewDecoder(in)
	if err := dec.Decode(&masks); err != nil {
		return err
	}
	if masks == nil || dec.Decode(new(any)) != io.EOF {
		return errors.New("expected one array")
	}
	rows := make([][3]int, len(masks))
	for i, m := range masks {
		if m == nil {
			return errors.New("null mask")
		}
		f, v, err := decide(*m)
		if err != nil {
			return err
		}
		rows[i] = [3]int{*m, f, v}
	}
	return json.NewEncoder(out).Encode(rows)
}

func main() {
	if err := replay(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
